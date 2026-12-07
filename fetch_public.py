# -*- coding: utf-8 -*-
"""
板块量价雷达 V2 合并版 - 公开标的（宽基指数 + ETF）抓取层。

取数优先级（可用 SOURCE_PRIORITY 一行调整主备顺序）：
    1. 腾讯日线      web.ifzq.gtimg.cn  不复权，收盘后当日 K 线即可用
    2. 新浪日线      akshare（index_zh_daily_sina / fund_etf_hist_sina）
    3. 东方财富日线  akshare（index_zh_hist_em / fund_etf_hist_em）兜底

任一来源拿到数据但最新交易日早于目标交易日时，再用「新浪实时报价」补当日一根 K 线
（仅当报价日期等于目标交易日、且报价时间已过 15:00 收盘时才写入，盘中快照一律拒绝）。

原则：
1. 只用真实公开行情接口；失败即标缺失/缓存，绝不填造数字。
2. 每个接口独立断路器（经 fetch.call_ak），单标的失败不影响其他标的。
3. 每个标的独立 CSV + 状态，原子写入；抓取失败不覆盖旧文件。
4. 记录数据日期、来源、取数时间、复权口径；日期滞后标 stale。
5. 腾讯日线不提供成交额：ETF 的成交额另从新浪 ETF 日线按日期对齐补，取不到就留空，
   不做估算（成交额缺失时 build 会按既定规则不计算成交额分位与规则分）。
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

# 主备顺序：改这一行即可换主源
SOURCE_PRIORITY = ("tencent", "sina", "eastmoney")

TX_BARS = 520        # 腾讯日线请求根数（≈2 年，够 250 日分位 + MA20 + 60 日趋势）
MIN_ROWS = 60        # 少于这个根数视为该源不可用（如腾讯北证50只回 1 根）
RT_TIMEOUT = 15
RT_CLOSE_HHMMSS = "15:00:00"   # 收盘前不写实时快照

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
      "Referer": "https://gu.qq.com/"}
SINA_H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
          "Referer": "https://finance.sina.com.cn/"}

COLS = ["日期", "开盘价", "最高价", "最低价", "收盘价", "成交量", "成交额", "趋势收盘", "复权口径"]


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


# 腾讯与新浪的前缀规则一致，单独命名便于阅读
def _tx_symbol(asset):
    return _sina_symbol(asset)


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


# ---------------------------------------------------------------- 腾讯日线
def _tx_daily(asset):
    """
    腾讯日线（bfq=不复权）。

    返回字段顺序是 [日期, 开, 收, 高, 低, 量]（注意「收」在「高/低」之前）。
    成交量单位是「手」，这里 ×100 统一成「股」，与新浪日线历史口径一致
    （成交量不参与评分，仅保持一致，避免新旧行单位混用）。
    """
    import pandas as pd
    import requests

    sym = _tx_symbol(asset)
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
           "?param=%s,day,,,%d,bfq" % (sym, TX_BARS))
    j = requests.get(url, headers=UA, timeout=25).json()
    node = (j.get("data") or {}).get(sym)
    if not node:
        raise FetchError("腾讯返回无该标的节点")
    k = node.get("day") or node.get("qfqday") or []
    if len(k) < MIN_ROWS:
        raise FetchError("腾讯日线仅 %d 根，不足 %d 根" % (len(k), MIN_ROWS))

    recs = []
    for row in k:
        if len(row) < 6:
            continue
        try:
            vol = float(row[5]) * 100.0
        except (TypeError, ValueError):
            vol = None
        recs.append({"日期": row[0], "开盘价": float(row[1]), "收盘价": float(row[2]),
                     "最高价": float(row[3]), "最低价": float(row[4]),
                     "成交量": vol, "成交额": None,
                     "趋势收盘": float(row[2]), "复权口径": "未复权（腾讯日线）"})
    df = pd.DataFrame(recs)
    if not len(df):
        raise FetchError("腾讯日线无有效行")
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
    return df.dropna(subset=["日期"]).sort_values("日期")


# ---------------------------------------------------------------- 新浪日线
def _sina_daily(asset):
    fn = "fund_etf_hist_sina" if asset["kind"] == "etf" else "index_zh_daily_sina"
    raw = call_ak(fn, symbol=_sina_symbol(asset))
    if raw is None or len(raw) == 0:
        raise FetchError("新浪空数据")
    return raw


def _sina_basis(asset):
    return "未复权（新浪源，无前复权）" if asset["kind"] == "etf" else "指数日线"


# ---------------------------------------------------------------- 东财日线
def _em_daily(asset, target):
    """东方财富：ETF 取未复权价 + 前复权趋势；指数取日线。"""
    import pandas as pd
    kind, code = asset["kind"], asset["code"]
    start = (target - dt.timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d")
    end = target.strftime("%Y%m%d")
    if kind == "etf":
        raw = call_ak("fund_etf_hist_em", symbol=code, period="daily",
                      start_date=start, end_date=end, adjust="")
        trend = call_ak("fund_etf_hist_em", symbol=code, period="daily",
                        start_date=start, end_date=end, adjust="qfq")
        df = _rename(raw, "前复权")
        t = _rename(trend, "前复权")[["日期", "收盘价"]].rename(columns={"收盘价": "趋势收盘"})
        return df.drop(columns=["趋势收盘"]).merge(t, on="日期", how="left")
    raw = call_ak("index_zh_hist_em", symbol=code, period="daily",
                  start_date=start, end_date=end)
    return _rename(raw, "指数日线")


# ---------------------------------------------------------------- 各源统一入口
def _fetch_from(src, asset, target):
    """按来源取一份 DataFrame，返回 (df, basis)。"""
    if src == "tencent":
        df = _tx_daily(asset)
        basis = "未复权（腾讯日线）"
        if asset["kind"] == "etf":
            try:
                import pandas as pd
                a = _rename(_sina_daily(asset), "未复权（新浪源）")
                a = a[["日期", "成交额"]].dropna(subset=["成交额"])
                if len(a):
                    df = df.drop(columns=["成交额"], errors="ignore").merge(a, on="日期", how="left")
                else:
                    raise FetchError("新浪 ETF 日线无成交额")
            except Exception as e:  # noqa: BLE001
                # 成交额补不到不影响价格与日期；留空并如实记录
                df["成交额"] = None
                basis = "未复权（腾讯日线；成交额缺失：%s）" % str(e)[:40]
        return df, basis
    if src == "sina":
        return _rename(_sina_daily(asset), _sina_basis(asset)), _sina_basis(asset)
    if src == "eastmoney":
        return _em_daily(asset, target), "前复权" if asset["kind"] == "etf" else "指数日线"
    raise FetchError("未知来源 %s" % src)


# ---------------------------------------------------------------- 新浪实时补当日
def _realtime_bar(asset, target):
    """
    用新浪实时报价补「当日」一根 K 线。

    只在报价日期 == 目标交易日、且报价时间已过 15:00:00 时接受；
    盘中快照（开高低收还在变）一律拒绝，避免把未收盘的不完整 K 线写进历史。

    字段（sh/sz 34 段、bj 39 段，前 32 段一致）：
        [1] 今开 [2] 昨收 [3] 现价 [4] 最高 [5] 最低
        [8] 成交量(手) [9] 成交额(元) [30] 日期 [31] 时间
    """
    import pandas as pd
    import requests

    sym = _sina_symbol(asset)
    r = requests.get("https://hq.sinajs.cn/list=" + sym, headers=SINA_H, timeout=RT_TIMEOUT)
    r.encoding = "gbk"
    if '"' not in r.text:
        raise FetchError("新浪实时空响应")
    f = r.text.split('"')[1].split(",")
    if len(f) < 32:
        raise FetchError("新浪实时字段不足(%d)，疑似代码无效" % len(f))
    day, tm = f[30].strip(), f[31].strip()
    if day != str(target):
        raise FetchError("新浪实时日期 %s ≠ 目标 %s" % (day or "空", target))
    if tm < RT_CLOSE_HHMMSS:
        raise FetchError("新浪实时为盘中快照(%s)，收盘前不写入" % tm)

    def _f(i):
        try:
            return float(f[i])
        except (TypeError, ValueError, IndexError):
            return None

    close = _f(3)
    if close is None or close <= 0:
        raise FetchError("新浪实时收盘价无效")
    vol = _f(8)
    row = {"日期": day, "开盘价": _f(1), "收盘价": close, "最高价": _f(4),
           "最低价": _f(5), "成交量": (vol * 100.0) if vol is not None else None,
           "成交额": _f(9), "趋势收盘": close, "复权口径": "未复权（新浪实时补当日）"}
    return pd.DataFrame([row])[COLS]


# ---------------------------------------------------------------- 取数主流程
def _trim(df, target):
    import pandas as pd
    df = df[pd.to_datetime(df["日期"], errors="coerce").dt.date <= target]
    if len(df) == 0:
        raise FetchError("无目标日前的数据")
    return df


def fetch_one(asset, target):
    """返回 (DataFrame, 来源, 复权口径)；全部来源失败抛 FetchError。"""
    import pandas as pd
    errors = []
    df = None
    hit = None
    basis = None
    for src in SOURCE_PRIORITY:
        try:
            d, b = _fetch_from(src, asset, target)
            d = _trim(d, target)
            if d is None or not len(d):
                raise FetchError("空数据")
            df, hit, basis = d, src, b
            break
        except Exception as e:  # noqa: BLE001
            errors.append("%s:%s" % (src, str(e)[:70]))
    if df is None:
        raise FetchError("；".join(errors))

    today = cal.now_sh().date().isoformat()
    # 最新交易日仍早于目标 → 用新浪实时补当日（仅当天，且需已收盘）
    last = str(df["日期"].iloc[-1])
    if last < str(target) and str(target) == today:
        try:
            bar = _realtime_bar(asset, target)
            df = pd.concat([df, bar], ignore_index=True)
            df = (df.drop_duplicates(subset=["日期"], keep="last")
                    .sort_values("日期").reset_index(drop=True))
            basis = "%s；当日补自新浪实时" % basis
        except Exception as e:  # noqa: BLE001
            errors.append("实时补当日:%s" % str(e)[:60])

    # 末行是当日但缺成交额（腾讯日线不提供、新浪日线当日还没滚动）→
    # 用新浪实时报价的成交额补这一格；取不到就留空，不估算。
    try:
        df = df.reset_index(drop=True)
        i = df.index[-1]
        if (str(df.at[i, "日期"]) == str(target) == today
                and pd.isna(df.at[i, "成交额"])):
            bar = _realtime_bar(asset, target)
            amt = bar["成交额"].iloc[0]
            if amt is not None and not pd.isna(amt) and float(amt) > 0:
                df.at[i, "成交额"] = float(amt)
                basis = "%s；当日成交额取自新浪实时" % basis
    except Exception as e:  # noqa: BLE001
        errors.append("当日成交额:%s" % str(e)[:50])

    if df is None or not len(df):
        raise FetchError("；".join(errors) or "无数据")
    return df, hit, basis


def _merge_history(old, fresh):
    """
    历史 + 本次：以本次为准，本次缺失的列值（如成交额）回填历史值。
    不能用 concat+keep="last"，否则新源不提供的列会被整列覆盖成空。
    """
    import pandas as pd
    if old is None or not len(old):
        return fresh
    cols = [c for c in COLS if c in fresh.columns] + \
           [c for c in fresh.columns if c not in COLS]
    o = old.copy()
    o["日期"] = pd.to_datetime(o["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
    o = o.dropna(subset=["日期"]).reindex(columns=cols)
    f = fresh.reindex(columns=cols)
    merged = (f.set_index("日期").combine_first(o.set_index("日期"))
              .reset_index().sort_values("日期").reset_index(drop=True))
    return merged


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
              "fetched_at": sh_now_str(), "priority": list(SOURCE_PRIORITY),
              "items": {}, "ok": 0, "stale": 0, "cached": 0, "missing": 0, "verified": 0}
    for asset in assets:
        key = asset_id(asset)
        path = public_path(asset)
        last = _last_date(path) if os.path.exists(path) else None
        item = {"kind": asset["kind"], "code": asset["code"], "name": asset["name"]}
        if last is not None and last >= target and not force:
            # 缓存日期已达目标交易日：数据可用，无需为同一交易日重复请求（否则易被限流）。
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
            merged = _merge_history(old, fresh)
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
