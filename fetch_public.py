# -*- coding: utf-8 -*-
"""
板块量价雷达 V2 合并版 - 公开标的（宽基指数 + ETF）抓取层。

原则：
1. 只用真实公开行情接口；失败即标缺失/缓存，绝不填造数字。
2. 新浪源优先（限制较松），东方财富源兜底；每个接口独立断路器。
3. 每个标的独立 CSV + 状态，原子写入；抓取失败不覆盖旧文件。
4. 记录数据日期、来源、取数时间、复权口径；日期滞后标 stale。
"""
import datetime as dt
import os

import market_calendar as cal
from core_public import asset_id, load_assets
from fetch import FetchError, call_ak, sh_now_str

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
PUBLIC_DIR = os.path.join(DATA, "public")
ASSETS_PATH = os.path.join(BASE, "assets.json")
PUBLIC_STATUS = os.path.join(DATA, "_public_status.json")
LOOKBACK_DAYS = 800


def _atomic_write_csv(df, path):
    tmp = path + ".tmp"
    df.to_csv(tmp, index=False, encoding="utf-8")
    os.replace(tmp, path)


def public_path(asset):
    return os.path.join(PUBLIC_DIR, asset["kind"] + "_" + asset["code"] + ".csv")


def _sina_symbol(asset):
    code = asset["code"]
    if asset["kind"] == "etf":
        return ("sh" if code.startswith("5") else "sz") + code
    if code.startswith(("000", "932")):
        return "sh" + code
    if code.startswith("399"):
        return "sz" + code
    if code.startswith("899"):
        return "bj" + code
    return "sh" + code


def _em_symbol(asset):
    return asset["code"]


def _rename(df, basis):
    """把新浪/东财的英文字段映射成统一中文列，保留趋势收盘。"""
    import pandas as pd
    mapping = {"date": "日期", "open": "开盘价", "high": "最高价", "low": "最低价",
               "close": "收盘价", "volume": "成交量", "amount": "成交额"}
    df = df.rename(columns={k: v for k, v in mapping.items() if k in df.columns})
    if "日期" not in df.columns or "收盘价" not in df.columns:
        raise ValueError("行情缺少日期或收盘")
    for col in ("开盘价", "最高价", "最低价", "成交量", "成交额"):
        if col not in df.columns:
            df[col] = None
    if "趋势收盘" not in df.columns:
        df["趋势收盘"] = df["收盘价"]
    df["复权口径"] = basis
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
    return df.dropna(subset=["日期"]).sort_values("日期")


def fetch_one(asset, target):
    """返回 (DataFrame, 来源, 复权口径)；全部失败抛 FetchError。"""
    import pandas as pd
    kind, code = asset["kind"], asset["code"]
    start = (target - dt.timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d")
    end = target.strftime("%Y%m%d")
    errors = []
    if kind == "etf":
        try:
            raw = call_ak("fund_etf_hist_sina", symbol=_sina_symbol(asset))
            df = _rename(raw, "未复权（新浪源，无前复权）")
            return _trim(df, target), "sina", "未复权（新浪源，无前复权）"
        except Exception as e:  # noqa: BLE001
            errors.append(f"sina:{str(e)[:70]}")
        try:
            raw = call_ak("fund_etf_hist_em", symbol=code, period="daily",
                          start_date=start, end_date=end, adjust="")
            trend = call_ak("fund_etf_hist_em", symbol=code, period="daily",
                            start_date=start, end_date=end, adjust="qfq")
            df = _rename(raw, "前复权")
            t = _rename(trend, "前复权")[["日期", "收盘价"]].rename(columns={"收盘价": "趋势收盘"})
            df = df.drop(columns=["趋势收盘"]).merge(t, on="日期", how="left")
            return _trim(df, target), "eastmoney", "前复权"
        except Exception as e:  # noqa: BLE001
            errors.append(f"em:{str(e)[:70]}")
        raise FetchError("；".join(errors))
    try:
        raw = call_ak("index_zh_daily_sina", symbol=_sina_symbol(asset))
        df = _rename(raw, "指数日线")
        return _trim(df, target), "sina", "指数日线"
    except Exception as e:  # noqa: BLE001
        errors.append(f"sina:{str(e)[:70]}")
    try:
        raw = call_ak("index_zh_hist_em", symbol=code, period="daily",
                      start_date=start, end_date=end)
        df = _rename(raw, "指数日线")
        return _trim(df, target), "eastmoney", "指数日线"
    except Exception as e:  # noqa: BLE001
        errors.append(f"em:{str(e)[:70]}")
    raise FetchError("；".join(errors))


def _trim(df, target):
    import pandas as pd
    df = df[pd.to_datetime(df["日期"], errors="coerce").dt.date <= target]
    if len(df) == 0:
        raise FetchError("无目标日前的数据")
    return df


def _last_date(path):
    try:
        import pandas as pd
        d = pd.read_csv(path, usecols=["日期"])
        last = pd.to_datetime(d["日期"], errors="coerce").max()
        return None if pd.isna(last) else last.date()
    except Exception:  # noqa: BLE001
        return None


def _cache_verified(path, target):
    """校验本地缓存确实覆盖目标交易日，且末行收盘价有效（缺失就是缺失，不补假数据）。"""
    try:
        import pandas as pd
        d = pd.read_csv(path, usecols=["日期", "收盘价"])
        if not len(d):
            return False
        day = pd.to_datetime(d["日期"], errors="coerce").max()
        close = pd.to_numeric(d["收盘价"], errors="coerce").iloc[-1]
        return (day is not None and not pd.isna(day) and day.date() == target
                and not pd.isna(close) and float(close) > 0)
    except Exception:  # noqa: BLE001
        return False


def collect_public(target, force=False):
    """抓取全部 21 个公开标的。force=True 时即使缓存已最新也重新抓取。返回状态字典。"""
    import pandas as pd
    os.makedirs(PUBLIC_DIR, exist_ok=True)
    assets = load_assets(ASSETS_PATH)
    report = {"dataset": "public_assets", "target_date": str(target),
              "fetched_at": sh_now_str(), "items": {}, "ok": 0, "stale": 0,
              "cached": 0, "missing": 0, "verified": 0}
    for asset in assets:
        key = asset_id(asset)
        path = public_path(asset)
        last = _last_date(path) if os.path.exists(path) else None
        item = {"kind": asset["kind"], "code": asset["code"], "name": asset["name"]}
        if last is not None and last >= target and not force:
            # 缓存日期已达目标交易日：数据可用，无需为同一交易日重复请求（否则易被限流）。
            # 只有末行日期 == 目标交易日且收盘有效时才计入 ok；其它情况仍标 cached。
            verified = (last == target and _cache_verified(path, target))
            item.update(status="ok" if verified else "cached", date=str(last),
                        source="本地缓存",
                        note=("目标交易日缓存（已校验，本次未重抓）" if verified
                              else "已是最新交易日，本次未重抓"))
            if verified:
                report["ok"] += 1
                report["verified"] += 1
            else:
                report["cached"] += 1
            report["items"][key] = item
            continue
        try:
            fresh, source, basis = fetch_one(asset, target)
            old = None
            if os.path.exists(path):
                try:
                    old = pd.read_csv(path)
                except Exception:  # noqa: BLE001
                    old = None
            if old is not None and len(old):
                merged = (pd.concat([old, fresh], ignore_index=True)
                          .drop_duplicates(subset=["日期"], keep="last")
                          .sort_values("日期"))
            else:
                merged = fresh
            _atomic_write_csv(merged, path)
            date = str(merged["日期"].iloc[-1])
            status = "ok" if date == str(target) else "stale"
            item.update(status=status, date=date, source=source, basis=basis,
                        rows=int(len(merged)),
                        error=None if status == "ok" else f"最新数据日 {date} 早于目标 {target}")
            report[status] += 1
        except Exception as e:  # noqa: BLE001
            status = "cached" if os.path.exists(path) else "missing"
            report[status] += 1
            item.update(status=status, date=str(last) if last else None,
                        source="本地缓存" if status == "cached" else None,
                        error=f"{type(e).__name__}: {str(e)[:100]}")
        report["items"][key] = item
        print(f"  {key}: {item['status']} {item.get('date') or ''}", flush=True)
    _atomic_json(report, PUBLIC_STATUS)
    return report


def _atomic_json(obj, path):
    import json
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
