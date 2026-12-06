"""公開前のデータを確かめる（自治体の担当者向け）。

すでに自治体標準オープンデータセットの形で作ったCSV／Excelを、公開する前に通して、
標準と合わないところ・使う側で壊れるところと、その直し方を一覧にする。値は書き換えない。

確かめること：
- 項目名が standards/ の定義と完全に一致しているか（全角・半角、以前の版の名前、足りない列）
- 4市の作業で実際に見つかった崩れ（Excelの指数表記で桁を失った法人番号、日付のシリアル値、
  市区町村の欄に入った住所全体、全角数字や長音の番地 など。odkit/clean.py と同じ規則）
- ID・名称・団体コードの空欄や重複
- 町字が町字マスター（アドレス・ベース・レジストリ）にあるか、町字IDが合っているか
- 緯度経度が空でないか、10進数か、入れ替わっていないか、ほかの行から大きく離れていないか

住所検索などネットワークは使わない。
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from pathlib import Path

from .clean import clean_row
from .normalize import PREFECTURE_RE, nfkc, outside_city, split_address, strip_city, to_decimal_degree
from .tables import _decode, read_table
from .townmaster import TownMaster, compare_key

KIT_ROOT = Path(__file__).resolve().parent.parent

FIX = "修正"     # 標準に合わない・使う側で壊れる
CHECK = "確認"   # 問題とは限らないが、人が見て決める

# 以前の版の標準で使われていた項目名 → 今の版の項目名
OLD_NAMES = {
    "バリアフリートイレ": "多目的トイレ",
    "盲導犬・介助犬、聴導犬同伴": "盲導犬・介助犬・聴導犬同伴",
    "画像_ライセンス": "画像ライセンス",
}

# clean.py の理由 → 直し方（それ以外は「直した後」の値をそのまま示す）
HOW = {
    "法人番号が13桁でない": "国税庁の法人番号公表サイトで13桁を確かめて入れ直す。Excelで開くときは、この列を文字列として読み込む",
    "市区町村の欄に住所全体が入っていた": "「{after}」にし、町字・番地は所在地_町字・所在地_番地以下へ",
    "Excelの日付シリアル値を日付に変換": "「{after}」にする。Excelで保存すると日付が数値になるので、列を文字列にする",
    "Excelの時刻（小数）をHH:MMに変換": "「{after}」にする。Excelで保存すると時刻が小数になるので、列を文字列にする",
    "町字IDの先頭の0が落ちていた": "「{after}」にする。Excelで開くときは、この列を文字列として読み込む",
}


# clean.py の理由（直したときの書き方）→ 確認結果での問題の書き方
PROBLEM = {
    "Excelの日付シリアル値を日付に変換": "日付がExcelのシリアル値になっている",
    "日付をYYYY-MM-DDの形に統一": "日付がYYYY-MM-DDの形でない",
    "Excelの時刻（小数）をHH:MMに変換": "時刻がExcelの小数になっている",
    "時刻をHH:MMの形に統一": "時刻がHH:MMの形でない",
    "市区町村の欄に住所全体が入っていた": "市区町村の欄に住所全体が入っている",
    "全角・半角の表記ゆれを統一": "数字・ハイフンに全角や長音が混じっている",
    "市外の住所の前に市の名前が付いていた": "市外の住所の前に市の名前が付いている",
    "住所の末尾の不要な「番」を削除": "住所の末尾に不要な「番」がある",
    "住所の市区町村名が重複していた": "住所の市区町村名が重なっている",
    "法人番号が13桁でない（Excelの指数表記などで桁が失われた）ため空欄に": "法人番号が13桁でない（Excelの指数表記などで桁が失われている）",
    "電話番号の表記を統一": "電話番号の書き方がそろっていない",
    "町字IDの先頭の0が落ちていた（Excelで数値として保存された）": "町字IDの先頭の0が落ちている（Excelで数値になった）",
}


def load_standard(version: str, name: str) -> list[str]:
    return json.loads((KIT_ROOT / "standards" / version / f"{name}.json").read_text("utf-8"))["columns"]


def standards(version: str) -> dict[str, list[str]]:
    return {p.stem: load_standard(version, p.stem) for p in sorted((KIT_ROOT / "standards" / version).glob("*.json"))}


FILE_HINTS = {"aed": ("aed",), "public_facility": ("public_facility", "公共施設"), "cultural_property": ("cultural", "文化財"),
              "evacuation_space": ("evacuation", "避難"), "tourism": ("tourism", "観光")}


def guess_standard(header: list[str], version: str, filename: str = "") -> str:
    """列名がいちばん多く重なる標準を選ぶ。同点ならファイル名を手がかりにする。"""
    keys = {nfkc(h) for h in header}
    std = standards(version)
    scores = {name: sum(nfkc(c) in keys for c in cols) for name, cols in std.items()}
    best = max(scores.values())
    tied = [k for k in std if scores[k] == best]
    hinted = [k for k in tied if any(h in filename.lower() for h in FILE_HINTS.get(k, ()))]
    return (hinted or sorted(tied, key=lambda k: len(std[k])))[0]


def read_rows(path: Path, sheet: str | None = None) -> tuple[list[str], list[tuple[int, list[str]]], str]:
    """(列名, [(ファイル上の行番号, 値のリスト)], 文字コード)。CSVは空行も数えて行番号を合わせる。"""
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        cols, rows = read_table(path, "xlsx", sheet=sheet)
        return cols, [(i + 2, [r.get(c, "") for c in cols]) for i, r in enumerate(rows)], "xlsx"
    data = path.read_bytes()
    if data.startswith(b"\xef\xbb\xbf"):
        enc = "utf-8-sig"
    else:
        try:
            data.decode("utf-8")
            enc = "utf-8"
        except UnicodeDecodeError:
            enc = "cp932"
    text = _decode(data, enc)
    reader = csv.reader(io.StringIO(text, newline=""))
    cols = [c.strip() for c in next(reader)]
    rows = []
    for values in reader:
        if any(v.strip() for v in values):
            rows.append((reader.line_num, [v.strip() for v in values]))
    return cols, rows, enc


class Checker:
    def __init__(self, path: Path, standard: str | None = None, version: str = "2026-08-01",
                 prefecture: str = "", city: str = "", wards: dict | None = None,
                 town_master: TownMaster | None = None, bbox: list | None = None, sheet: str | None = None):
        self.path = path
        self.version = version
        self.header, self.rows, self.encoding = read_rows(path, sheet)
        self.standard = standard or guess_standard(self.header, version, path.name)
        self.cols = load_standard(version, self.standard)
        self.pref, self.city = prefecture, city
        self.wards = dict(wards or {})
        self.tm = town_master
        self.bbox = bbox
        self.issues: list[dict] = []

    def add(self, line, rid, col, value, level, problem, how) -> None:
        self.issues.append({"行": line, "ID": rid, "項目": col, "値": value, "区分": level, "問題": problem, "直し方": how})

    # ---------- ファイル・項目名 ----------
    def check_file(self) -> None:
        if self.encoding == "utf-8":
            self.add("", "", "", "", CHECK, "BOMなしのUTF-8（Excelで開くと文字化けする）", "UTF-8（BOM付き）で保存する")
        elif self.encoding == "cp932":
            self.add("", "", "", "", CHECK, "文字コードがShift_JIS", "UTF-8（BOM付き）で保存する")

    def map_header(self) -> dict[str, str]:
        """標準の項目名 → ファイルの列名。名前が少し違うだけの列も対応させ、値の確認は続ける。"""
        found: dict[str, str] = {}
        by_key = {nfkc(h): h for h in self.header}
        old = {new: o for o, new in OLD_NAMES.items()}
        for c in self.cols:
            if c in self.header:
                found[c] = c
            elif nfkc(c) in by_key:
                h = by_key[nfkc(c)]
                found[c] = h
                self.add(1, "", h, "", FIX, "項目名の全角・半角が標準と違う", f"「{c}」にする")
            elif c in old and old[c] in self.header:
                found[c] = old[c]
                self.add(1, "", old[c], "", FIX, "以前の版の標準の項目名", f"「{c}」にする")
            else:
                self.add(1, "", c, "", FIX, "標準の項目がない", "この項目名の列を足す（値がなければ空欄でよい）")
        used = set(found.values())
        for n, h in enumerate(self.header, 1):
            if h and h not in used:
                self.add(1, "", h, "", CHECK, "標準にない項目",
                         "標準の項目に移すか備考にまとめる。独自の列として残すなら標準の列の後ろに置く")
            elif not h:
                self.add(1, "", f"{n}列目", "", FIX, "項目名が空の列がある", "列を消すか、項目名を付ける")
        order = [h for h in self.header if h in used]
        if len(found) == len(self.cols) and order != [found[c] for c in self.cols]:
            self.add(1, "", "", "", CHECK, "列の並びが標準と違う", "standards の定義と同じ順に並べる")
        return found

    # ---------- 行 ----------
    def infer_city(self, rows: list[dict]) -> None:
        if not self.city:
            names = Counter(nfkc(r.get("地方公共団体名", "")) for r in rows if r.get("地方公共団体名"))
            if names:
                full = names.most_common(1)[0][0]
                m = PREFECTURE_RE.match(full)
                if m:
                    self.pref, self.city = m.group(1), full[len(m.group(1)):]
        if self.city and not self.wards:
            # 政令指定都市：所在地_市区町村が「さいたま市浦和区」のような値なら区とみなす
            for r in rows:
                v = nfkc(r.get("所在地_市区町村", ""))
                rest = v[len(self.city):] if v.startswith(self.city) else ""
                if re.fullmatch(r"[^\d\s-]{1,4}区", rest):
                    self.wards[rest] = ""

    def ward_of(self, r: dict) -> str:
        v = nfkc(r.get("所在地_市区町村", ""))
        rest = v[len(self.city):] if self.city and v.startswith(self.city) else ""
        if rest in self.wards:
            return rest
        if self.tm:
            return self.tm.ward_of(strip_city(nfkc(r.get("所在地_連結表記", "")), self.pref, self.city))[0]
        return ""

    def check_rows(self, found: dict[str, str]) -> None:
        idx = {h: i for i, h in enumerate(self.header)}
        rows = []
        for line, values in self.rows:
            r = {c: (values[idx[h]] if idx[h] < len(values) else "") for c, h in found.items()}
            rows.append((line, r))
        self.infer_city([r for _, r in rows])
        ids = Counter(r.get("ID", "") for _, r in rows if r.get("ID"))
        pts = []
        for line, r in rows:
            rid = r.get("ID", "")
            self.check_basic(line, rid, r, ids, found)
            self.check_clean(line, rid, r, found)
            self.check_town(line, rid, r, found)
            p = self.check_coord(line, rid, r, found)
            if p:
                pts.append((line, rid, p))
        self.check_spread(pts, found)

    def check_basic(self, line, rid, r, ids, found) -> None:
        if "ID" in found and not rid:
            self.add(line, rid, found["ID"], "", FIX, "IDが空", "行ごとに重ならないIDを入れる")
        elif ids.get(rid, 0) > 1:
            self.add(line, rid, found["ID"], rid, FIX, f"IDが重なっている（{ids[rid]}行）", "行ごとに重ならないIDにする")
        if "名称" in found and not r.get("名称"):
            self.add(line, rid, found["名称"], "", FIX, "名称が空", "施設などの名前を入れる")
        for c in ("全国地方公共団体コード", "所在地_全国地方公共団体コード"):
            v = r.get(c, "")
            if c in found and v and not re.fullmatch(r"\d{6}", nfkc(v)):
                self.add(line, rid, found[c], v, FIX, "団体コードが6桁でない",
                         "検査数字を含む6桁にする（Excelで先頭の0や桁が落ちていないか確かめる）")

    def check_clean(self, line, rid, r, found) -> None:
        if not (self.pref and self.city):
            return
        work = dict(r)
        for col, before, after, why in clean_row(work, self.pref, self.city, tuple(self.wards)):
            key = next((k for k in HOW if why.startswith(k)), None)
            how = HOW[key].format(after=after) if key else f"「{after}」にする"
            level = CHECK if why.startswith(("全角・半角", "電話番号の表記", "日付をYYYY", "時刻をHH")) else FIX
            self.add(line, rid, found.get(col, col), before, level, PROBLEM.get(why, why), how)

    def check_town(self, line, rid, r, found) -> None:
        town, joined = r.get("所在地_町字", ""), r.get("所在地_連結表記", "")
        if not self.city or (joined and outside_city(joined, self.pref, self.city)):
            return
        ward = self.ward_of(r)
        if not town:
            if joined and strip_city(nfkc(joined), self.pref, self.city).replace(ward, "", 1):
                s = (self.tm.split(joined, self.pref, self.city) if self.tm
                     else split_address(joined.replace(self.city + ward, self.city, 1), self.pref, self.city))
                how = (f"所在地_町字に「{s['所在地_町字']}」、所在地_番地以下に「{s['所在地_番地以下']}」"
                       if s else "連結表記を町字と番地以下に分けて入れる")
                self.add(line, rid, found.get("所在地_町字", "所在地_町字"), "", CHECK, "町字が空（連結表記には住所がある）", how)
            elif not joined:
                self.add(line, rid, found.get("所在地_連結表記", "所在地_連結表記"), "", CHECK, "住所がない", "所在地を入れる")
            return
        prefix = nfkc(r.get("所在地_都道府県", "") + r.get("所在地_市区町村", "")) + nfkc(town)
        if joined and r.get("所在地_市区町村", "").startswith(self.city) and not compare_key(joined).startswith(compare_key(prefix)):
            self.add(line, rid, found.get("所在地_連結表記", "所在地_連結表記"), joined, CHECK,
                     "連結表記と、分けた住所（都道府県・市区町村・町字）が合わない", "どちらかを直して同じ住所にする")
        if not self.tm:
            return
        hit = self.tm.town_id(town, ward)
        chome = self.chome_of(town, ward) if not hit else []
        if chome:
            self.add(line, rid, found["所在地_町字"], town, CHECK, "丁目が書かれていない（町字マスターでは丁目ごとに分かれている）",
                     f"丁目まで書く（「{town}」は{chome[0]}〜{chome[-1]}丁目）。複数の丁目にまたがるならそのままでよい")
            return
        if not hit:
            s = self.tm.split(joined, self.pref, self.city) if joined else None
            how = (f"町字マスターの「{s['所在地_町字']}」（町字ID {s['町字ID']}）にし、残りは番地以下へ"
                   if s and s.get("町字ID") else "町字マスターにある町字で書く")
            self.add(line, rid, found["所在地_町字"], town, FIX, "町字が町字マスターにない", how)
            return
        official, tid = hit
        if official != nfkc(town):
            self.add(line, rid, found["所在地_町字"], town, CHECK, "町字の表記が町字マスターと違う", f"「{official}」にする")
        if "町字ID" in found:
            cur = r.get("町字ID", "")
            if not cur:
                self.add(line, rid, found["町字ID"], "", CHECK, "町字IDが空", f"「{tid}」を入れる")
            elif nfkc(cur).zfill(7) != tid:  # 0の欠落そのものは値の崩れとして別に出る
                self.add(line, rid, found["町字ID"], cur, CHECK, "町字IDが町字と合わない",
                         f"町字と町字IDのどちらが正しいか確かめて合わせる（町字マスターでは「{official}」は{tid}）")

    def chome_of(self, town: str, ward: str) -> list[int]:
        """「大成町」のように、丁目に分かれた町を丁目なしで書いたとき、その丁目の番号。"""
        from .townmaster import _key
        part = self.tm.parts.get(ward)
        entry = part and part.oaza.get(part.alias.get(_key(town), ""))
        return sorted(entry["chome"]) if entry and not entry["id"] else []

    def check_coord(self, line, rid, r, found):
        if "緯度" not in found or "経度" not in found:
            return None
        a, b = r.get("緯度", ""), r.get("経度", "")
        if not a and not b:
            self.add(line, rid, "緯度・経度", "", CHECK, "位置がない（地図やAPIの地図表示に載らない）",
                     "住所から位置を求めて入れる（このキットの build で付けられる）")
            return None
        if not a or not b:
            self.add(line, rid, "緯度・経度", f"{a} / {b}", FIX, "緯度と経度の片方だけが入っている", "両方入れるか、両方空にする")
            return None
        if re.search(r"[、,，\s]", nfkc(a)) or re.search(r"[、,，\s]", nfkc(b)):
            self.add(line, rid, "緯度・経度", f"{a} / {b}", FIX, "1つのセルに複数の地点が入っている",
                     "1行に1地点にする（ほかの地点は別の行にするか備考へ）")
            return None
        lat, lon = to_decimal_degree(a), to_decimal_degree(b)
        if lat is None or lon is None:
            self.add(line, rid, "緯度・経度", f"{a} / {b}", FIX, "緯度経度が数値として読めない", "10進数の度で入れる")
            return None
        for col, v, x in (("緯度", a, lat), ("経度", b, lon)):
            try:
                float(nfkc(v))
            except ValueError:
                self.add(line, rid, found[col], v, FIX, "度分秒で書かれている", f"10進数の度「{x}」にする")
        if 120 <= lat <= 155 and 20 <= lon <= 46:
            self.add(line, rid, "緯度・経度", f"{a} / {b}", FIX, "緯度と経度が入れ替わっている", "緯度と経度の値を入れ替える")
            return None
        if not (20 <= lat <= 46 and 122 <= lon <= 154):
            self.add(line, rid, "緯度・経度", f"{a} / {b}", FIX, "日本の範囲の外", "値を確かめる（10進数の度、世界測地系）")
            return None
        joined = r.get("所在地_連結表記", "")
        if self.city and joined and outside_city(joined, self.pref, self.city):
            return None  # 市外の施設は範囲の確認をしない
        if self.bbox:
            s, w, n, e = self.bbox
            if not (s <= lat <= n and w <= lon <= e):
                self.add(line, rid, "緯度・経度", f"{a} / {b}", CHECK, "市の範囲の外", "市外の施設でなければ位置を確かめる")
        return lat, lon

    def check_spread(self, pts, found) -> None:
        """ほかの行の中央から 0.2度（約20km）以上離れた点。build の範囲の自動決定と同じ考え方。"""
        if len(pts) < 10 or self.bbox:
            return
        mid = lambda xs: sorted(xs)[len(xs) // 2]
        mlat, mlon = mid([p[0] for _, _, p in pts]), mid([p[1] for _, _, p in pts])
        for line, rid, (lat, lon) in pts:
            if abs(lat - mlat) >= 0.2 or abs(lon - mlon) >= 0.2:
                self.add(line, rid, "緯度・経度", f"{lat} / {lon}", CHECK, "ほかの行から約20km以上離れている",
                         "市外の施設でなければ位置を確かめる")

    def run(self) -> list[dict]:
        self.check_file()
        found = self.map_header()
        self.check_rows(found)
        return self.issues


def write_issues(path: Path, issues: list[dict]) -> None:
    cols = ["行", "ID", "項目", "値", "区分", "問題", "直し方"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, lineterminator="\r\n")
        w.writerow(cols)
        for it in issues:
            w.writerow([it[c] for c in cols])


def summarize(ck: Checker, issues: list[dict], examples: int = 3) -> str:
    lines = [f"{ck.path.name}：{len(ck.rows)}行、標準「{ck.standard}」（{ck.version}版）として確かめました"]
    where = f"{ck.pref}{ck.city}" if ck.city else "市町村がわからないため、住所と表記の確認は省略"
    lines.append(f"  市町村：{where}　町字マスター：{'あり' if ck.tm else 'なし（町字の確認は省略）'}")
    n = Counter(it["区分"] for it in issues)
    lines.append(f"  修正 {n.get(FIX, 0)}件 / 確認 {n.get(CHECK, 0)}件")
    groups: dict[tuple, list[dict]] = {}
    for it in issues:
        groups.setdefault((it["区分"], it["問題"]), []).append(it)
    for (level, problem), its in sorted(groups.items(), key=lambda kv: (kv[0][0] != FIX, -len(kv[1]))):
        lines.append(f"  [{level}] {problem}：{len(its)}件")
        if all(it["行"] == 1 for it in its):  # 項目名の問題は名前を並べる
            if len({it["直し方"] for it in its}) == 1:
                names = "、".join(it["項目"] for it in its)
                lines.append(f"      {names[:300]}{'…' if len(names) > 300 else ''} → {its[0]['直し方']}")
            else:
                lines.extend(f"      {it['項目']} → {it['直し方']}" for it in its[:10])
            continue
        for it in its[:examples]:
            at = f"{it['行']}行目" if it["行"] else "ファイル"
            val = f"「{it['値']}」" if it["値"] else ""
            val = re.sub(r"\s*[\r\n]+\s*", "⏎", val)
            lines.append(f"      {at} {it['項目']}{val} → {re.sub(chr(10), '⏎', it['直し方'])}")
    return "\n".join(lines)
