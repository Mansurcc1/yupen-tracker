"""Build only public assets; never reads portfolio.json or embeds local holdings."""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from core import ROOT, analyze, asset_id, load_assets, now_cn, write_json
from fetch import load_cache


def make_payload(assets, data_dir):
    data_dir = Path(data_dir)
    cache = load_cache(data_dir / "cache.json")
    try:
        status = json.loads((data_dir / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        status = {}
    result = {
        "schema": 1, "built_at": now_cn().isoformat(timespec="seconds"),
        "attempted_at": status.get("attempted_at"), "expected_date": status.get("expected_date"),
        "calendar_basis": status.get("calendar_basis", "未获取"), "assets": [],
    }
    for asset in assets:
        key = asset_id(asset)
        entry = cache.get("entries", {}).get(key)
        item = {**asset, "id": key, "quality": "missing", "error": None}
        if entry:
            try:
                metrics = analyze(entry["raw"], entry["trend"], entry["basis"])
                recent = status.get("items", {}).get(key, {"status": "cached"})
                item.update(metrics)
                item["quality"] = recent.get("status", "cached")
                item["fetched_at"] = entry.get("fetched_at")
                item["error"] = recent.get("error")
                if status.get("expected_date") and metrics["date"] < status["expected_date"] and item["quality"] == "ok":
                    item["quality"] = "stale"
            except (KeyError, ValueError, TypeError, IndexError):
                item["quality"] = "invalid"
                item["error"] = "数据校验失败"
        else:
            item["error"] = status.get("items", {}).get(key, {}).get("error")
        result["assets"].append(item)
    return result


def build(out=ROOT / "site", data_dir=ROOT / "data"):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    allowed = {"index.html", "app.js", "styles.css", "market-data.js", ".nojekyll"}
    unexpected = [p.name for p in out.iterdir() if p.name not in allowed or not p.is_file() or p.is_symlink()]
    if unexpected:
        raise ValueError("发布目录含非白名单文件，请另选空目录，避免泄漏：" + ", ".join(unexpected))
    payload = make_payload(load_assets(), data_dir)
    # Allowlist publishing: no project root copy, no raw cache or config/private data.
    for name in ("index.html", "app.js", "styles.css"):
        shutil.copyfile(ROOT / "web" / name, out / name)
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    (out / "market-data.js").write_text("window.MARKET_DATA = " + text + ";\n", encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    write_json(ROOT / "data" / "build-status.json", {
        "built_at": payload["built_at"], "valid_quotes": sum("close" in a for a in payload["assets"]),
        "total": len(payload["assets"]), "output": str(out),
    })
    print("Built " + str(out / "index.html"))
    print("No live data is fabricated. Missing data remain explicitly empty.")
    return payload


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "site")
    args = parser.parse_args()
    build(args.output)
