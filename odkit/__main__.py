"""使い方:

  python -m odkit discover 川口市 --slug kawaguchi   県のポータルから候補を探して設定の下書きを作る
  python -m odkit fetch   cities/soka.toml          元データと町字マスターをダウンロード
  python -m odkit inspect cities/soka.toml          元データの列名と先頭行を書き出す（AI の対応づけ用）
  python -m odkit build   cities/soka.toml [--offline]  標準形式に整えて output/ に書き出す
  python -m odkit status  cities/soka.toml          確認待ちの件数を表示
  python -m odkit check   公開前.csv [--config cities/soka.toml]  公開前のデータの不備と直し方を一覧にする
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

from .pipeline import Pipeline, load_config, standard_columns
from .report import write_readme
from .tables import read_table


def cmd_fetch(cfg: dict) -> None:
    p = Pipeline(cfg)
    for key, ds in cfg["datasets"].items():
        for inp in p.inputs(ds):
            if not inp["source"].startswith("http"):
                print(f"[{key}] ローカルのファイルを使います: {inp['source']}")
                continue
            dest = p.source_path(inp, key)
            dest.parent.mkdir(parents=True, exist_ok=True)
            req = urllib.request.Request(inp["source"], headers={"User-Agent": "municipal-opendata-kit"})
            with urllib.request.urlopen(req, timeout=60) as res:
                dest.write_bytes(res.read())
            print(f"[{key}] 取得しました: {dest}")
    if cfg["city"].get("town_master", True) is True:
        from .townmaster import URL
        for code, dest in zip(p.town_master_codes, p.town_master_paths):
            dest.parent.mkdir(parents=True, exist_ok=True)
            req = urllib.request.Request(URL.format(code=code), headers={"User-Agent": "municipal-opendata-kit"})
            with urllib.request.urlopen(req, timeout=60) as res:
                dest.write_bytes(res.read())
            print(f"[町字マスター] 取得しました: {dest}")


def cmd_inspect(cfg: dict) -> None:
    p = Pipeline(cfg)
    report = {"city": cfg["city"], "standard_version": cfg["standard_version"], "datasets": {}}
    for key, ds in cfg["datasets"].items():
        entries = []
        for n, inp in enumerate(p.inputs(ds)):
            path = p.source_path(inp, key)
            entry = {"input": n, "source": str(path), "current_mapping": inp.get("columns", {}),
                     "notes": inp.get("notes", []), "passthrough": inp.get("passthrough", False)}
            if path.exists():
                cols, rows = read_table(path, inp.get("format", "csv"), inp.get("encoding", "auto"), inp.get("sheet"))
                flt = inp.get("filter")
                if flt:
                    rows = [r for r in rows if flt["contains"] in r.get(flt["column"], "")]
                used = json.dumps([inp.get("columns", {}), inp.get("notes", []), inp.get("count_split", {})], ensure_ascii=False)
                entry.update({"source_columns": cols, "rows": len(rows), "samples": rows[:5],
                              "unmapped_source_columns": [c for c in cols if f'"{c}"' not in used and "{" + c + "}" not in used]})
            else:
                entry["error"] = "元データがまだありません（fetch するか手で置く）"
            entries.append(entry)
        report["datasets"][key] = {"standard": ds["standard"],
                                   "standard_columns": standard_columns(cfg["standard_version"], ds["standard"]),
                                   "inputs": entries}
    out = p.work / "inspect.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), "utf-8")
    print(f"書き出しました: {out}")


def cmd_build(cfg: dict, offline: bool) -> int:
    p = Pipeline(cfg, offline=offline)
    todo = len(p.geocoder.cache)
    print(f"build を始めます（住所検索のキャッシュ {todo}件。新しい住所は1件1秒ほどかけて検索します）")
    summary = p.run()
    readme = write_readme(cfg, summary, p.out)
    print(f"出力: {p.out}")
    for key, s in summary["datasets"].items():
        prec = " ".join(f"{k}={v}" for k, v in s["precision"].items() if v)
        print(f"  {key}: {s['total']}件（元データで位置あり {s['had_coords']}件）{prec}")
    if summary["outside"]:
        print(f"  市外の施設: {len(summary['outside'])}件（範囲チェックの対象外）")
    if not summary["town_master"]:
        print("  町字マスターなし：住所の分け方は簡易な規則による（fetch で取得すると町字IDも付きます）")
    if summary["geocoder_failed"]:
        print(f"  住所検索に失敗: {summary['geocoder_failed']}件 → 時間をおいてもう一度 build すると、続きから検索します")
    print(f"  判断を反映: {summary['review_applied']}件 / 確認待ち: {summary['review_pending']}件")
    if summary["review_pending"]:
        print(f"  → Claude Code で /odkit-review を実行してください（{p.work / 'review' / 'queue.json'}）")
    print(f"README: {readme}")
    return 0


def cmd_status(cfg: dict) -> None:
    p = Pipeline(cfg)
    q = p.work / "review" / "queue.json"
    if not q.exists():
        print("まだ build していません")
        return
    data = json.loads(q.read_text("utf-8"))
    kinds: dict[str, int] = {}
    human = 0
    for it in data["items"]:
        kinds[it["kind"]] = kinds.get(it["kind"], 0) + 1
        human += it.get("waiting_for") == "human"
    print(f"確認待ち {data['pending']}件 {kinds}（うち人の判断待ち {human}件）")


def cmd_discover(city: str, slug: str | None) -> int:
    from .discover import discover

    if not slug:
        raise SystemExit("--slug を付けてください（例：--slug kawaguchi）")
    base = Path(__file__).resolve().parent.parent
    r = discover(city, slug, base)
    print(f"{city}：ポータルのデータセット {r['dataset_count']}件（組織ID {r['organization_id']}）")
    for key, cands in r["candidates"].items():
        if not cands:
            print(f"  {key}: 見つかりませんでした")
        for c in cands:
            files = "、".join(f"{x['file']}（{x['updated']}）" for x in c["resources"])
            print(f"  {key}: {c['title']} → {files}")
    print(f"下書き: cities/{slug}.draft.toml / 詳細: work/{slug}/discover.json")
    return 0


def cmd_check(a) -> int:
    from .check import Checker, summarize, write_issues
    from .townmaster import TownMaster

    target = Path(a.config)
    if not target.exists():
        raise SystemExit(f"ファイルがありません: {target}")
    kw: dict = {}
    if a.city_config:
        cfg = load_config(Path(a.city_config))
        p = Pipeline(cfg)
        kw = {"version": cfg["standard_version"], "prefecture": p.pref, "city": p.name, "wards": p.wards,
              "town_master": p.town_master}
        if isinstance(cfg["city"].get("bbox"), list):
            kw["bbox"] = cfg["city"]["bbox"]
    if a.town_master:
        kw["town_master"] = TownMaster.load([Path(x) for x in a.town_master])
    ck = Checker(target, standard=a.standard, sheet=a.sheet, **kw)
    issues = ck.run()
    out = Path(a.out) if a.out else target.with_name(f"{target.stem}_確認結果.csv")
    write_issues(out, issues)
    print(summarize(ck, issues))
    print(f"一覧: {out}")
    return 1 if any(it["区分"] == "修正" for it in issues) else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="odkit", description="自治体オープンデータを標準形式に整える")
    ap.add_argument("command", choices=["discover", "fetch", "inspect", "build", "status", "check"])
    ap.add_argument("config", help="設定ファイル（discover のときは市町村名、check のときは確かめるCSV／Excel）")
    ap.add_argument("--offline", action="store_true", help="住所検索をキャッシュだけで行う")
    ap.add_argument("--slug", help="discover：設定ファイル名などに使う英字名（例 kawaguchi）")
    ap.add_argument("--standard", help="check：標準の種類（aed など。省くと列名から判定）")
    ap.add_argument("--config", dest="city_config", help="check：市の設定ファイル（区・町字マスター・範囲を使う）")
    ap.add_argument("--town-master", action="append", help="check：町字マスターのファイル（zip/csv。複数可）")
    ap.add_argument("--sheet", help="check：Excel のシート名")
    ap.add_argument("--out", help="check：一覧の書き出し先（省くと元のファイルの隣に「_確認結果.csv」）")
    a = ap.parse_args(argv)
    if a.command == "check":
        return cmd_check(a)
    if a.command == "discover":
        return cmd_discover(a.config, a.slug)
    cfg = load_config(Path(a.config))
    if a.command == "fetch":
        cmd_fetch(cfg)
    elif a.command == "inspect":
        cmd_inspect(cfg)
    elif a.command == "build":
        return cmd_build(cfg, a.offline)
    else:
        cmd_status(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
