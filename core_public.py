# -*- coding: utf-8 -*-
"""
公开标的（宽基指数 + ETF）校验与指标计算。

只做纯计算，不联网、不写文件，便于单元测试。
沿用旧版 21 资产（assets.json）的 MA20 观察口径：
  - 报价用未复权收盘（ETF 分红/拆分会影响，明确披露）
  - 趋势用前复权收盘（ETF），指数用自身日线
  - 分位基于此前最多 250 个有效观测，严格小于当前值，至少 30 个样本
  - 规则分 = 趋势 25 + 量价 25 + 价格位置 20，归一到 100，属于启发式，不是五维评级
缺失输入不补默认值：无法计算时返回 None，页面显示「—」。
"""
from __future__ import annotations

import math
from datetime import datetime
from statistics import fmean

FLAT_BAND = 0.0015      # 与 V2 行业口径一致：±0.15% 内视为持平
MIN_PERCENTILE_SAMPLES = 30
PCT_WINDOW = 250
MIN_TREND_BARS = 20

ALIASES = {
    "日期": "date", "开盘": "open", "开盘价": "open", "收盘": "close", "收盘价": "close",
    "最高": "high", "最高价": "high", "最低": "low", "最低价": "low",
    "成交量": "volume", "成交额": "amount", "涨跌幅": "pct_chg", "趋势收盘": "trend_close",
}


def finite(value, positive=False):
    """严格数值转换：布尔、NaN、inf、非正数（positive=True）都视为缺失。"""
    try:
        if isinstance(value, bool):
            return None
        num = float(value)
        if not math.isfinite(num) or (positive and num <= 0):
            return None
        return num
    except (TypeError, ValueError):
        return None


def normalize(records, max_date=None):
    """按列名映射，绝不按列位置猜；拒绝非法价格。返回按日期升序的列表。"""
    if not records:
        raise ValueError("行情为空")
    out = {}
    for record in records:
        row = {ALIASES.get(k, k): v for k, v in record.items()}
        if "date" not in row or "close" not in row:
            raise ValueError("缺少日期或收盘字段")
        day = str(row["date"])[:10]
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("无效行情日期") from exc
        if max_date and day > max_date:
            continue
        close = finite(row["close"], positive=True)
        if close is None:
            raise ValueError("无效收盘价：" + day)
        cleaned = {"date": day, "close": close}
        for key in ("open", "high", "low", "volume", "amount", "pct_chg", "trend_close"):
            value = finite(row.get(key))
            if key in ("volume", "amount") and value is not None and value < 0:
                value = None
            cleaned[key] = value
        if cleaned["trend_close"] is None:
            cleaned["trend_close"] = close
        out[day] = cleaned
    result = sorted(out.values(), key=lambda r: r["date"])
    if not result:
        raise ValueError("没有有效行情")
    return result


def percentile(history, value):
    """严格小于当前值的历史占比（%），窗口最多 250 个此前观测，样本不足返回 (None, n)。"""
    valid = [v for x in history if (v := finite(x)) is not None][-PCT_WINDOW:]
    value = finite(value)
    if len(valid) < MIN_PERCENTILE_SAMPLES or value is None:
        return None, len(valid)
    return round(100 * sum(x < value for x in valid) / len(valid), 1), len(valid)


def analyze(rows, basis="日线"):
    """
    rows: normalize() 结果。
    返回指标字典；任何缺失维度都是 None，不做猜测。
    """
    if len(rows) < 2:
        raise ValueError("至少需要 2 个交易日")
    latest = rows[-1]
    trend_closes = [r["trend_close"] for r in rows]
    price_pct, price_n = percentile([r["close"] for r in rows[:-1]], latest["close"])
    amount_pct, amount_n = percentile([r["amount"] for r in rows[:-1]], latest["amount"])

    pct_chg = finite(latest.get("pct_chg"))
    if pct_chg is None:
        prev = rows[-2]["close"]
        pct_chg = (latest["close"] / prev - 1) * 100 if prev else None

    result = {
        "date": latest["date"], "close": latest["close"],
        "pct_chg": None if pct_chg is None else round(pct_chg, 2),
        "trend_close": trend_closes[-1], "trend_basis": basis,
        "state": "UNKNOWN", "ma20": None, "deviation": None, "duration": None,
        "transition_date": None, "observed_since": None, "left_censored": True,
        "next_threshold": None,
        "price_percentile": price_pct, "price_samples": price_n,
        "amount_percentile": amount_pct, "amount_samples": amount_n,
        "history": [{"date": r["date"], "close": r["trend_close"]} for r in rows[-60:]],
        "score": None, "score_parts": None,
    }
    if len(trend_closes) < MIN_TREND_BARS:
        return result

    states = []
    for i in range(MIN_TREND_BARS - 1, len(trend_closes)):
        average = fmean(trend_closes[i - MIN_TREND_BARS + 1:i + 1])
        band = abs(average) * FLAT_BAND
        delta = trend_closes[i] - average
        states.append("FLAT" if abs(delta) <= band else ("YES" if delta > 0 else "NO"))
    state = states[-1]
    duration = 1
    for previous in reversed(states[:-1]):
        if previous != state:
            break
        duration += 1
    start = len(trend_closes) - duration
    ma = fmean(trend_closes[-MIN_TREND_BARS:])
    censored = duration == len(states)
    result.update({
        "state": state, "ma20": ma,
        "deviation": (trend_closes[-1] / ma - 1) * 100,
        "duration": duration,
        "observed_since": rows[start]["date"], "left_censored": censored,
        "transition_date": None if censored else rows[start]["date"],
        # x == 最近20日趋势收盘均值 的解 => x == 最近19日均值（同一复权尺度）
        "next_threshold": fmean(trend_closes[-MIN_TREND_BARS + 1:]),
    })

    # 启发式规则分（明确不是五维评级）。输入不足就不评分。
    if price_pct is not None and amount_pct is not None and pct_chg is not None:
        trend_score = (15 + (5 if 3 <= duration <= 15 else 0) +
                       (5 if 2 <= result["deviation"] <= 8 else 0)) if state == "YES" else 0
        if state == "YES" and 1 <= pct_chg <= 3 and 40 <= amount_pct <= 70:
            volume_score = 25
        elif state == "YES" and amount_pct > 85:
            volume_score = 15
        elif state == "NO" and pct_chg < -1 and amount_pct < 30:
            volume_score = 10
        else:
            volume_score = 12
        location_score = 20 * (1 - price_pct / 100)
        result["score_parts"] = {
            "trend": trend_score, "volume_price": volume_score,
            "price_location": round(location_score, 2),
        }
        result["score"] = round((trend_score + volume_score + location_score) / 70 * 100, 1)
    return result


def load_assets(path):
    """读取并校验公开资产配置（仅 kind/code/name，禁止持仓字段）。"""
    import json
    from pathlib import Path
    import re
    assets = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(assets, list) or not assets:
        raise ValueError("assets.json 必须是非空数组")
    seen = set()
    for a in assets:
        if not isinstance(a, dict) or set(a) != {"kind", "code", "name"}:
            raise ValueError("每项只能包含 kind、code、name；不要在公开配置中放持仓")
        if a["kind"] not in ("etf", "index") or not isinstance(a["code"], str) or not re.fullmatch(r"\d{6}", a["code"]):
            raise ValueError("kind 只能是 etf/index；code 必须是六位字符串")
        if not isinstance(a["name"], str) or not a["name"].strip() or len(a["name"]) > 80:
            raise ValueError("name 必须是 1-80 字的非空名称")
        key = a["kind"] + ":" + a["code"]
        if key in seen:
            raise ValueError("重复标的：" + key)
        seen.add(key)
    return assets


def asset_id(asset):
    return asset["kind"] + ":" + asset["code"]
