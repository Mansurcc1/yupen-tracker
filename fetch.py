# -*- coding: utf-8 -*-
"""
板块量价雷达 V2 - 数据抓取层（修复版）

修复要点：
1. 期望数据日由「上海收盘时刻 + 交易日历」决定，不再「缓存 >= 昨天就跳过」。
2. 每个网络调用都有硬超时、有限重试、按接口的断路保护，失败不伪装成功。
3. 所有 CSV 原子写入（临时文件 + os.replace），抓取失败绝不覆盖旧数据。
4. 每个数据集都记录取数时间（上海）、数据日期、状态、覆盖数，写入 data/_status.json。
5. 快照来源没有日期字段：用交易日历 + 日线最新交易日锚定，并标注「推定」。
6. 资金流写入日期列与取数时间；没有日期的旧缓存不会被当成当日数据。
"""
import argparse
import concurrent.futures as futures
import datetime as dt
import json
import os
import time

import market_calendar as cal

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")

LOOKBACK_DAYS = 560
TIMEOUT = 30          # 单次调用硬超时（秒）
RETRIES = 3           # 有限重试
BACKOFF = 2.0         # 退避基数
CIRCUIT_FAILS = 4     # 同一接口连续失败阈值
CIRCUIT_COOLDOWN = 90 # 断开后冷却（秒）
HIST_RETRY_ROUNDS = 6 # 日线未到期望交易日时的重试轮数
HIST_RETRY_WAIT = 300 # 每轮重试等待（秒）；6 轮 ≈ 30 分钟

STATUS_PATH = os.path.join(DATA, "_status.json")
UNIVERSE_PATH = os.path.join(DATA, "_universe.json")

_BREAKER = {}


def sh_now_str():
    return cal.now_sh().strftime("%Y-%m-%d %H:%M:%S")


def sf(name):
    return name.replace("/", "_").replace("\\", "_")


def _atomic_write_csv(df, path):
    """临时文件 + os.replace，失败不破坏旧文件。"""
    tmp = path + ".tmp"
    df.to_csv(tmp, index=False, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(obj, path):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class FetchError(Exception):
    pass


def call_ak(fn_name, **kwargs):
    """
    带超时 + 重试 + 断路器的 AKShare 调用。
    fn_name 是 akshare 的函数名；kwargs 传参。
    """
    st = _BREAKER.setdefault(fn_name, {"fails": 0, "open_until": 0.0})
    if time.time() < st["open_until"]:
        raise FetchError(f"{fn_name} 断路器打开，跳过（冷却中）")

    import akshare as ak
    fn = getattr(ak, fn_name)
    last = None
    for attempt in range(1, RETRIES + 1):
        ex = futures.ThreadPoolExecutor(max_workers=1)
        try:
            fut = ex.submit(lambda: fn(**kwargs))
            res = fut.result(timeout=TIMEOUT)
            st["fails"] = 0
            return res
        except futures.TimeoutError:
            last = f"超时>{TIMEOUT}s"
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {str(e)[:120]}"
        finally:
            ex.shutdown(wait=False)
        if attempt < RETRIES:
            time.sleep(BACKOFF * attempt)
    st["fails"] += 1
    if st["fails"] >= CIRCUIT_FAILS:
        st["open_until"] = time.time() + CIRCUIT_COOLDOWN
        last = f"{last}（连续失败{st['fails']}次，断路器打开）"
    raise FetchError(last or "未知错误")


def fetch_trade_calendar():
    """取 AKShare 交易日历并缓存；失败不影响主流程（回退内置日历）。"""
    info = {"dataset": "trade_calendar", "attempts": 3, "fetched_at": sh_now_str()}
    # AKShare 1.20.45 起更名为 calendar_trade_date_hist_sina，旧名保留兜底
    df = None
    for fn in ("calendar_trade_date_hist_sina", "tool_trade_date_hist_sina"):
        try:
            df = call_ak(fn)
            info["function"] = fn
            break
        except Exception as e:  # noqa: BLE001
            info["error"] = str(e)[:160]
    try:
        if df is None:
            raise FetchError(info.get("error", "日历为空"))
        days = sorted({d for d in df["trade_date"].tolist()})
        out = [{"trade_date": str(d), "fetched_at": sh_now_str()} for d in days]
        import pandas as pd
        _atomic_write_csv(pd.DataFrame(out), cal.CAL_PATH)
        info.update(status="ok", rows=len(out), data_date=str(days[-1]) if days else None,
                    error=None)
    except Exception as e:  # noqa: BLE001
        info.update(status="fallback", rows=0, data_date=None,
                    error=f"日历获取失败，回退内置日历：{str(e)[:120]}")
    return info


def get_universe():
    """行业清单 + 当日快照（同花顺行业板块汇总）。"""
    df = call_ak("stock_board_industry_summary_ths")
    if df is None or len(df) == 0:
        raise FetchError("行业汇总为空")
    return df


def _summary_cols(df):
    """兼容不同版本的列名。"""
    amt_col = next((c for c in df.columns if c.startswith("总成交额")), None)
    if amt_col is None:
        raise FetchError(f"快照缺少总成交额列：{list(df.columns)[:8]}")
    return amt_col


def fetch_histories(target):
    """日线：只补到 target 交易日，增量合并，原子写入。"""
    names = [sf(n) for n in get_names()]
    ok, skipped, fail = 0, 0, []
    t0 = time.time()
    for i, name in enumerate(names, 1):
        path = os.path.join(DATA, name + ".csv")
        start = (target - dt.timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d")
        old = None
        if os.path.exists(path):
            try:
                import pandas as pd
                old = pd.read_csv(path)
                if len(old) and "日期" in old.columns:
                    last = pd.to_datetime(old["日期"], errors="coerce").max()
                    if last is not None and last.date() >= target:
                        skipped += 1
                        continue
                    start = (last.date() - dt.timedelta(days=5)).strftime("%Y%m%d")
            except Exception:  # noqa: BLE001
                old = None
        try:
            df = call_ak("stock_board_industry_index_ths", symbol=name,
                         start_date=start, end_date=target.strftime("%Y%m%d"))
            if df is None or len(df) == 0:
                raise FetchError("空数据")
            import pandas as pd
            if old is not None and len(old):
                df = (pd.concat([old, df])
                      .drop_duplicates(subset="日期", keep="last")
                      .sort_values("日期"))
            _atomic_write_csv(df, path)
            ok += 1
        except Exception as e:  # noqa: BLE001
            fail.append({"板块": name, "错误": str(e)[:120]})
        if i % 20 == 0:
            print(f"  日线 {i}/{len(names)}  {time.time() - t0:.0f}s", flush=True)
    return {"dataset": "histories", "ok": ok, "skipped": skipped,
            "failed": len(fail), "fail_sample": fail[:10],
            "fetched_at": sh_now_str(), "target_date": str(target)}


def _history_latest(target, names):
    """统计日线缓存里 latest 交易日的覆盖情况（用于锚定快照日期）。"""
    import pandas as pd
    have = {}
    for name in names:
        p = os.path.join(DATA, sf(name) + ".csv")
        if not os.path.exists(p):
            continue
        try:
            d = pd.read_csv(p, usecols=["日期"])
            last = pd.to_datetime(d["日期"], errors="coerce").max()
            if last is not None:
                have[name] = last.date()
        except Exception:  # noqa: BLE001
            continue
    if not have:
        return None, 0, 0
    latest = max(have.values())
    at_latest = sum(1 for v in have.values() if v == latest)
    return latest, at_latest, len(have)


def fetch_summary(target, names, anchor):
    """
    当日快照（来源无日期字段）。
    日期判定：交易日历 given target；并用日线最新交易日做锚。
    如果日线锚定日 != target，仍按 target 记录，但标注日期为「推定」且降低可信度。
    """
    df = get_universe()
    amt_col = _summary_cols(df)
    if anchor and anchor < target:
        basis = f"交易日历推定(target={target})；日线最新={anchor}，滞后"
        confidence = "low"
    elif anchor == target:
        basis = f"交易日历+日线锚定({target})"
        confidence = "high"
    else:
        basis = f"仅交易日历推定({target})"
        confidence = "medium"
    import pandas as pd
    snap = pd.DataFrame({
        "日期": str(target),
        "板块": df["板块"].astype(str),
        "涨跌幅": df["涨跌幅"],
        "成交额": df[amt_col],
        "上涨家数": df["上涨家数"],
        "下跌家数": df["下跌家数"],
    })
    snap["日期依据"] = basis
    snap["日期推定"] = "yes"
    path = os.path.join(DATA, "_summary.csv")
    if os.path.exists(path):
        old = pd.read_csv(path)
        snap = (pd.concat([old, snap], ignore_index=True)
                .drop_duplicates(subset=["日期", "板块"], keep="last")
                .sort_values(["日期", "板块"]))
    _atomic_write_csv(snap, path)
    covered = int((snap["日期"] == str(target)).sum())
    return {"dataset": "summary", "status": "ok", "rows": int(len(df)),
            "covered_today": covered, "data_date": str(target),
            "date_inferred": True, "date_confidence": confidence,
            "date_basis": basis, "fetched_at": sh_now_str()}


def fetch_flow(target):
    """资金流：行业净额（来源定义），写日期 + 取数时间 + 交易日历依据。"""
    import pandas as pd
    frames, errors = {}, []
    for period, key in [("即时", "net1"), ("3日排行", "net3"),
                        ("5日排行", "net5"), ("10日排行", "net10")]:
        try:
            d = call_ak("stock_fund_flow_industry_ths", symbol=period)
            if d is None or len(d) == 0 or "行业" not in d.columns:
                raise FetchError("空数据或缺少行业列")
            frames[key] = d.set_index("行业")["净额"]
        except Exception as e:  # noqa: BLE001
            errors.append(f"{period}: {str(e)[:80]}")
        time.sleep(0.5)
    if not frames:
        return {"dataset": "flow", "status": "failed", "rows": 0, "data_date": None,
                "error": "; ".join(errors)[:200], "fetched_at": sh_now_str()}
    out = pd.DataFrame(frames)
    out.index.name = "板块"
    out = out.reset_index()
    out["日期"] = str(target)
    out["取数时间"] = sh_now_str()
    out["日期依据"] = "交易日历推定（接口无日期字段）"
    out["单位"] = "亿元"
    out["口径"] = "来源定义的行业板块净流入额"
    path = os.path.join(DATA, "_flow.csv")
    _atomic_write_csv(out, path)
    status = "ok" if len(errors) == 0 else "partial"
    return {"dataset": "flow", "status": status, "rows": int(len(out)),
            "data_date": str(target), "date_inferred": True,
            "fetched_at": sh_now_str(), "error": "; ".join(errors)[:200] or None}


def get_names():
    if os.path.exists(UNIVERSE_PATH):
        try:
            with open(UNIVERSE_PATH, encoding="utf-8") as f:
                names = json.load(f).get("names") or []
            if names:
                return names
        except Exception:  # noqa: BLE001
            pass
    df = get_universe()
    return [str(x) for x in df["板块"].tolist()]


def save_universe(names):
    _atomic_write_json({"names": list(names), "source": "同花顺行业板块汇总",
                        "fetched_at": sh_now_str()}, UNIVERSE_PATH)


def evaluate_status(status, target, names):
    """把各数据集状态汇总成完整/不完整。"""
    import pandas as pd
    latest, at_latest, have = _history_latest(target, names)
    total = len(names)
    hist_ratio = (at_latest / total) if total else 0.0
    problems = []
    stale_notes = []
    expected = str(target)
    # 数据源当日 K 线未滚动（latest < expected）属可预期 stale：不算失败，也不补假数据。
    source_lag = bool(latest is not None and str(latest) < expected)
    if latest is None:
        problems.append("日线缓存为空")
    elif str(latest) > expected:
        problems.append(f"日线最新交易日 {latest} 晚于期望 {expected}")
    if hist_ratio < 0.95:
        problems.append(f"日线最新交易日{latest}覆盖 {at_latest}/{total}")
    s = status.get("summary") or {}
    if s.get("covered_today", 0) < total * 0.95:
        (stale_notes if source_lag else problems).append(
            f"快照覆盖 {s.get('covered_today', 0)}/{total}")
    f = status.get("flow") or {}
    if f.get("status") not in ("ok", "partial"):
        problems.append("资金流抓取失败")
    elif str(f.get("data_date")) != (str(latest) if source_lag else expected):
        (stale_notes if source_lag else problems).append(
            f"资金流日期 {f.get('data_date')} 与分析日未对齐")
    if source_lag:
        stale_notes.insert(0, f"日线最新交易日 {latest} ≠ 期望 {expected}"
                             "（数据源当日 K 线尚未更新）")
    status["coverage"] = {
        "universe": total,
        "history_latest_date": str(latest) if latest else None,
        "history_at_latest": at_latest,
        "history_ratio": round(hist_ratio, 3),
    }
    status["integrity"] = ("incomplete" if problems else
                           ("stale" if stale_notes else "complete"))
    status["problems"] = problems
    status["stale_notes"] = stale_notes
    status["expected_trade_date"] = str(target)
    status["generated_at"] = sh_now_str()
    return status


def probe():
    """最小真实取数（小路径），写到 .probe/，不污染 data/。"""
    out = os.path.join(BASE, ".probe")
    os.makedirs(out, exist_ok=True)
    e = cal.expected_data_date()
    target = e["expected"]
    print("期望数据日:", target, e["basis"])
    report = {"expected": str(target), "basis": e["basis"], "calendar": e["calendar"],
              "checked_at": sh_now_str()}
    try:
        df = get_universe()
        print("行业数:", len(df), "列:", list(df.columns)[:8])
        report["universe"] = len(df)
        report["summary_ok"] = True
    except Exception as ex:  # noqa: BLE001
        report["summary_ok"] = False
        report["summary_error"] = str(ex)[:150]
    try:
        import pandas as pd
        d = call_ak("stock_board_industry_index_ths", symbol="银行",
                    start_date=(target - dt.timedelta(days=20)).strftime("%Y%m%d"),
                    end_date=target.strftime("%Y%m%d"))
        d.to_csv(os.path.join(out, "probe_bank.csv"), index=False, encoding="utf-8")
        report["history_ok"] = bool(d is not None and len(d))
        report["history_last"] = str(pd.to_datetime(d["日期"]).max().date()) if len(d) else None
        report["history_rows"] = int(len(d)) if d is not None else 0
        print("日线样本:", report["history_rows"], "行, 最新", report.get("history_last"))
    except Exception as ex:  # noqa: BLE001
        report["history_ok"] = False
        report["history_error"] = str(ex)[:150]
    try:
        d = call_ak("stock_fund_flow_industry_ths", symbol="5日排行")
        report["flow_ok"] = bool(d is not None and len(d))
        report["flow_rows"] = int(len(d)) if d is not None else 0
        report["flow_cols"] = list(d.columns)[:8] if d is not None else []
        print("资金流样本:", report["flow_rows"], "行, 列", report["flow_cols"])
    except Exception as ex:  # noqa: BLE001
        report["flow_ok"] = False
        report["flow_error"] = str(ex)[:150]
    with open(os.path.join(out, "probe_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true", help="最小真实取数测试")
    ap.add_argument("--public-only", action="store_true", help="只更新宽基指数/ETF")
    ap.add_argument("--skip-public", action="store_true", help="只更新 90 行业，不动公开标的")
    ap.add_argument("--force-public", action="store_true", help="公开标的即使已最新也重新抓取")
    args = ap.parse_args()
    if args.probe:
        probe()
        return 0

    os.makedirs(DATA, exist_ok=True)
    e = cal.expected_data_date()
    target = e["expected"]
    print(f"上海时间 {sh_now_str()} | 期望数据日 {target} | {e['basis']}", flush=True)
    if args.public_only:
        import fetch_public
        report = fetch_public.collect_public(target, force=args.force_public)
        print("公开标的:", {k: report[k] for k in ("ok", "stale", "cached", "missing")})
        return 0 if report["missing"] == 0 and report["stale"] == 0 else 2
    status = {"expected": str(target), "basis": e["basis"],
              "calendar": e["calendar"], "started_at": sh_now_str()}

    status["trade_calendar"] = fetch_trade_calendar()

    # 行业清单（失败则沿用上次缓存清单，仍标记问题）
    try:
        udf = get_universe()
        names = [str(x) for x in udf["板块"].tolist()]
        save_universe(names)
        status["universe"] = {"status": "ok", "rows": len(names)}
    except Exception as ex:  # noqa: BLE001
        names = get_names()
        status["universe"] = {"status": "cached", "rows": len(names),
                              "error": str(ex)[:150]}
    print(f"行业 {len(names)} 个", flush=True)

    status["histories"] = fetch_histories(target)
    anchor, at_latest, have = _history_latest(target, names)
    print(f"日线锚定: 最新 {anchor}, 覆盖 {at_latest}/{have}", flush=True)

    # 同花顺行业指数当日 K 线在收盘后并非立刻可用：若最新交易日仍早于期望交易日，
    # 说明源尚未更新，而不是抓取成功。按轮次等待重试，避免把滞后数据当成当日数据。
    if anchor != target:
        retry_log = []
        for rnd in range(1, HIST_RETRY_ROUNDS + 1):
            print(f"日线最新 {anchor} ≠ 期望 {target}；第 {rnd}/{HIST_RETRY_ROUNDS} 轮，"
                  f"{HIST_RETRY_WAIT}s 后重试", flush=True)
            time.sleep(HIST_RETRY_WAIT)
            r = fetch_histories(target)
            retry_log.append({"round": rnd, "ok": r["ok"], "skipped": r["skipped"],
                              "failed": r["failed"]})
            anchor, at_latest, have = _history_latest(target, names)
            print(f"  第 {rnd} 轮后日线最新 {anchor}, 覆盖 {at_latest}/{have}", flush=True)
            if anchor == target:
                break
        status["histories"]["retry"] = retry_log
    status["histories"]["anchor"] = str(anchor) if anchor else None

    try:
        status["summary"] = fetch_summary(target, names, anchor)
    except Exception as ex:  # noqa: BLE001
        status["summary"] = {"dataset": "summary", "status": "failed",
                             "covered_today": 0, "data_date": None,
                             "error": str(ex)[:180], "fetched_at": sh_now_str()}

    status["flow"] = fetch_flow(target)

    if not args.skip_public:
        import fetch_public
        print("抓取宽基指数 / ETF（21 个公开标的）", flush=True)
        status["public_assets"] = fetch_public.collect_public(target)
        p = status["public_assets"]
        print("公开标的:", {k: p[k] for k in ("ok", "stale", "cached", "missing")})

    status = evaluate_status(status, target, names)
    _atomic_write_json(status, STATUS_PATH)
    print("数据集状态:", json.dumps(
        {k: (v.get("status") if isinstance(v, dict) else v) for k, v in status.items()
         if k in ("histories", "summary", "flow")}, ensure_ascii=False))
    print("完整性:", status["integrity"], status["problems"])
    # 退出码：只有真实缺陷才 2；数据源尚未更新（stale）是可预期结果，按 0 退出。
    return 0 if status["integrity"] in ("complete", "stale") else 2


if __name__ == "__main__":
    raise SystemExit(main())
