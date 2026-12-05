# -*- coding: utf-8 -*-
"""
A 股交易日历与「期望数据日」判定（fetch / build 共用）。

原则：
1. 期望数据日 = 上海时间 + 收盘时刻 + 交易日历 三者共同决定，不再用「缓存 >= 昨天就跳过」。
2. 交易日历优先使用 AKShare 的交易日历缓存（data/_trade_calendar.csv，带取数时间）；
   若不可用，退回内置节假日表（2024-2026 已校验，其他年份只能按工作日估算并标记 estimated）。
3. 日历覆盖不足时必须显式标记 estimated，不允许把猜测当成已验证。
"""
import os
import datetime as dt

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
CAL_PATH = os.path.join(DATA, "_trade_calendar.csv")

SH_TZ = dt.timezone(dt.timedelta(hours=8))

# 收盘 15:00，沪深同花顺板块数据一般在 15:00-15:20 之间完成日终更新；
# 留 40 分钟缓冲，与 GitHub Actions 的 UTC 07:40（北京 15:40）一致。
CLOSE_TIME = dt.time(15, 0)
SETTLE_TIME = dt.time(15, 40)

# 交易所休市日（只列落在工作日、会导致「非交易日」的日期）。
# 来源：国务院节假日安排 + 沪深交易所休市公告。2024-2026 为已核对区间。
VERIFIED_HOLIDAYS = {
    # 2024
    "2024-01-01", "2024-02-09", "2024-02-12", "2024-02-13", "2024-02-14",
    "2024-02-15", "2024-02-16", "2024-04-04", "2024-04-05", "2024-05-01",
    "2024-05-02", "2024-05-03", "2024-06-10", "2024-09-16", "2024-09-17",
    "2024-10-01", "2024-10-02", "2024-10-03", "2024-10-04", "2024-10-07",
    # 2025
    "2025-01-01", "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31",
    "2025-02-03", "2025-02-04", "2025-04-04", "2025-05-01", "2025-05-02",
    "2025-05-05", "2025-06-02", "2025-10-01", "2025-10-02", "2025-10-03",
    "2025-10-06", "2025-10-07", "2025-10-08",
    # 2026
    "2026-01-01", "2026-01-02", "2026-02-16", "2026-02-17", "2026-02-18",
    "2026-02-19", "2026-02-20", "2026-04-06", "2026-05-01", "2026-05-04",
    "2026-05-05", "2026-06-19", "2026-09-25", "2026-10-01", "2026-10-02",
    "2026-10-05", "2026-10-06", "2026-10-07",
}
VERIFIED_RANGE = (dt.date(2024, 1, 1), dt.date(2026, 12, 31))


def now_sh():
    """当前上海时间（带时区）。"""
    return dt.datetime.now(SH_TZ)


def _load_calendar_days():
    """读取 AKShare 交易日历缓存；返回 (set(datetime.date), 取数时间字符串) 或 (None, None)。"""
    if not os.path.exists(CAL_PATH):
        return None, None
    try:
        import pandas as pd
        df = pd.read_csv(CAL_PATH)
        col = "trade_date" if "trade_date" in df.columns else df.columns[0]
        days = set(pd.to_datetime(df[col], errors="coerce").dropna().dt.date)
        fetched = None
        if "fetched_at" in df.columns and len(df):
            fetched = str(df["fetched_at"].dropna().iloc[-1])
        return (days or None), fetched
    except Exception:
        return None, None


def calendar_info(today=None):
    """返回日历元信息：source / verified / coverage。"""
    today = today or now_sh().date()
    days, fetched = _load_calendar_days()
    if days and (today in days or today >= min(days) and today <= max(days)):
        return {
            "source": "akshare_cache",
            "verified": True,
            "coverage": f"{min(days)}~{max(days)}",
            "fetched_at": fetched,
        }
    lo, hi = VERIFIED_RANGE
    return {
        "source": "builtin",
        "verified": lo <= today <= hi,
        "coverage": f"{lo}~{hi}",
        "note": None if lo <= today <= hi else "超出内置日历覆盖区间，按工作日估算",
    }


def is_trading_day(d):
    """是否为交易日。缓存日历优先；否则内置节假日表；覆盖外按工作日估算。"""
    days, _ = _load_calendar_days()
    if days and (d in days or min(days) <= d <= max(days)):
        return d in days
    if d.weekday() >= 5:
        return False
    if VERIFIED_RANGE[0] <= d <= VERIFIED_RANGE[1]:
        return d.strftime("%Y-%m-%d") not in VERIFIED_HOLIDAYS
    return True  # 覆盖外：仅按工作日估算，调用方需标记 estimated


def prev_trading_day(d):
    """严格早于 d 的上一个交易日。"""
    cur = d - dt.timedelta(days=1)
    for _ in range(40):
        if is_trading_day(cur):
            return cur
        cur -= dt.timedelta(days=1)
    return cur


def latest_trading_day_on_or_before(d):
    cur = d
    for _ in range(40):
        if is_trading_day(cur):
            return cur
        cur -= dt.timedelta(days=1)
    return cur


def expected_data_date(now=None):
    """
    期望已收盘数据日：
      - 交易日 且 已过 15:40  -> 当天
      - 交易日 但未到 15:40   -> 上一个交易日（当天尚未形成可信日线）
      - 非交易日               -> 最近一个交易日
    返回 dict(expected, intraday, calendar{...}, basis)
    """
    now = now or now_sh()
    today = now.date()
    trading = is_trading_day(today)
    info = calendar_info(today)
    if trading and now.time() >= SETTLE_TIME:
        return {"expected": today, "intraday": False,
                "basis": "交易日且已过收盘缓冲(15:40)", "calendar": info}
    if trading and now.time() >= CLOSE_TIME:
        return {"expected": prev_trading_day(today), "intraday": False,
                "basis": "已收盘但未过15:40缓冲，取上一交易日", "calendar": info}
    if trading:
        return {"expected": prev_trading_day(today), "intraday": True,
                "basis": "交易日盘中，最后可信日线为上一交易日", "calendar": info}
    return {"expected": latest_trading_day_on_or_before(today), "intraday": False,
            "basis": "非交易日，取最近交易日", "calendar": info}


def trading_days_between(a, b):
    """[a, b] 区间内的交易日数量（含端点）。"""
    if b < a:
        return 0
    n, cur = 0, a
    while cur <= b:
        if is_trading_day(cur):
            n += 1
        cur += dt.timedelta(days=1)
    return n


if __name__ == "__main__":
    e = expected_data_date()
    print("上海时间:", now_sh().strftime("%Y-%m-%d %H:%M:%S"))
    print("期望数据日:", e["expected"], "|", e["basis"])
    print("日历:", e["calendar"])
