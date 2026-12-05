"""Bounded live collection. Cache is never represented as a successful refresh."""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import queue
import sys
import time
from datetime import timedelta
from pathlib import Path

from core import ROOT, asset_id, load_assets, normalize, now_cn, write_json


def worker(result_queue, mode, asset, start, end):
    try:
        import akshare as ak
        if mode == "calendar":
            frame = ak.calendar_trade_date_hist_sina()
            result_queue.put({"dates": [str(x)[:10] for x in frame["trade_date"].tolist()]})
            return
        kwargs = {"symbol": asset["code"], "period": "daily", "start_date": start, "end_date": end}
        if asset["kind"] == "etf":
            raw = ak.fund_etf_hist_em(**kwargs, adjust="")
            trend = ak.fund_etf_hist_em(**kwargs, adjust="qfq")
            basis = "前复权日线"
        else:
            raw = ak.index_zh_hist_em(**kwargs)
            trend = raw
            basis = "指数日线"
        cutoff = end[:4] + "-" + end[4:6] + "-" + end[6:]
        raw_rows = normalize(raw.to_dict("records"), cutoff)
        trend_rows = normalize(trend.to_dict("records"), cutoff)
        if raw_rows[-1]["date"] != trend_rows[-1]["date"]:
            raise ValueError("未复权报价与前复权数据日期不一致")
        result_queue.put({"raw": raw_rows, "trend": trend_rows, "basis": basis, "akshare_version": ak.__version__})
    except Exception as exc:
        # Store only the error class; provider errors can include full URLs or environment details.
        result_queue.put({"error": type(exc).__name__})


def bounded_call(mode, asset=None, start="", end="", timeout=45):
    context = mp.get_context("spawn")
    channel = context.Queue()
    child = context.Process(target=worker, args=(channel, mode, asset, start, end))
    child.start()
    try:
        result = channel.get(timeout=timeout)
    except queue.Empty:
        result = {"error": "Timeout"}
    finally:
        child.join(timeout=1)
        if child.is_alive():
            child.terminate()
            child.join(timeout=3)
        channel.close()
    return result


def closed_date(now):
    # Reject intraday candles. Closing data can still be delayed; no real-time claim.
    day = now.date()
    if (now.hour, now.minute) < (15, 30):
        day -= timedelta(days=1)
    return day


def expected_session(now, dates):
    day = closed_date(now)
    # Only trust a calendar that covers the requested date.
    if dates and max(dates) >= day.isoformat():
        sessions = [x for x in dates if x <= day.isoformat()]
        if sessions:
            return max(sessions), "交易日历"
    while day.weekday() > 4:
        day -= timedelta(days=1)
    return day.isoformat(), "工作日估计（节假日未核实）"


def load_cache(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if data.get("schema") == 1 else {"schema": 1, "entries": {}}
    except (OSError, ValueError, AttributeError):
        return {"schema": 1, "entries": {}}


def collect(assets, data_dir, only=None, timeout=45):
    data_dir = Path(data_dir)
    path = data_dir / "cache.json"
    cache = load_cache(path)
    now = now_cn()
    end = closed_date(now).strftime("%Y%m%d")
    start = (now.date() - timedelta(days=800)).strftime("%Y%m%d")
    calendar = bounded_call("calendar", timeout=20)
    expected, calendar_basis = expected_session(now, calendar.get("dates", []))
    entries = cache.get("entries", {})
    report = {"attempted_at": now.isoformat(timespec="seconds"), "expected_date": expected,
              "calendar_basis": calendar_basis, "items": {}, "fresh_count": 0,
              "requested_count": sum(not only or asset_id(a) in only for a in assets)}
    # Invalidate prior success immediately; interruption must not retain an old success flag.
    for asset in assets:
        key = asset_id(asset)
        report["items"][key] = {"status": "cached" if key in entries else "missing", "error": "NotCompleted"}
    write_json(data_dir / "status.json", report)
    fresh_count = 0
    rate_limited = False
    for asset in assets:
        key = asset_id(asset)
        if only and key not in only:
            report["items"][key] = {"status": "not_requested"}
            continue
        result = {"error": "RateLimitCircuitOpen"} if rate_limited else bounded_call("quotes", asset, start, end, timeout)
        if result.get("error") in ("Push2RateLimitError", "RateLimitError"):
            rate_limited = True
        if result.get("error") in ("Timeout", "ConnectionError", "ReadTimeout", "ProxyError"):
            time.sleep(1)
            result = bounded_call("quotes", asset, start, end, timeout)
        if "error" in result:
            status = "cached" if key in entries else "missing"
            report["items"][key] = {"status": status, "error": result["error"]}
            print(f"{key}: {status} ({result['error']})", flush=True)
        else:
            old = entries.get(key, {})
            old_date = old.get("raw", [{}])[-1].get("date", "")
            if result["raw"][-1]["date"] < old_date:
                report["items"][key] = {"status": "cached", "error": "DateRegression"}
                print(f"{key}: refused date regression", flush=True)
                continue
            entries[key] = {**result, "fetched_at": now.isoformat(timespec="seconds")}
            status = "ok" if result["raw"][-1]["date"] == expected else "stale"
            report["items"][key] = {"status": status}
            fresh_count += status == "ok"
            print(f"{key}: {status} {result['raw'][-1]['date']}", flush=True)
        write_json(path, {"schema": 1, "entries": entries})
    report["fresh_count"] = fresh_count
    report["requested_count"] = sum(not only or asset_id(a) in only for a in assets)
    write_json(data_dir / "status.json", report)
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="+", help="公开标的ID，例如 etf:588000 index:000300")
    parser.add_argument("--timeout", type=int, default=45)
    args = parser.parse_args()
    assets = load_assets()
    if args.only and not set(args.only) <= {asset_id(a) for a in assets}:
        parser.error("--only 包含未配置标的")
    if not 5 <= args.timeout <= 120:
        parser.error("--timeout 必须介于5和120秒")
    report = collect(assets, ROOT / "data", set(args.only or []), args.timeout)
    print(f"Fresh rows: {report['fresh_count']}/{report['requested_count']}")
    return 0 if report["fresh_count"] == report["requested_count"] else 2


if __name__ == "__main__":
    mp.freeze_support()
    sys.exit(main())
