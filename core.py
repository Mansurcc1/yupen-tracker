"""Pure-Python validation and indicators; no network or third-party imports."""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import fmean

CN = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent


def now_cn():
    return datetime.now(CN)


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temp.replace(path)


def finite(value, positive=False):
    try:
        if isinstance(value, bool):
            return None
        num = float(value)
        if not math.isfinite(num) or (positive and num <= 0):
            return None
        return num
    except (TypeError, ValueError):
        return None


def load_assets(path=ROOT / "assets.json"):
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
            raise ValueError("name 必须是1-80字的非空名称")
        key = asset_id(a)
        if key in seen:
            raise ValueError("重复标的：" + key)
        seen.add(key)
    return assets


def asset_id(asset):
    return asset["kind"] + ":" + asset["code"]


ALIASES = {"日期": "date", "开盘": "open", "收盘": "close", "最高": "high", "最低": "low",
           "成交量": "volume", "成交额": "amount", "涨跌幅": "pct_chg"}


def normalize(records, max_date=None):
    """Map by field NAME, never by positional column count; reject malformed prices."""
    if not records:
        raise ValueError("接口返回空数据")
    out = {}
    for record in records:
        row = {ALIASES.get(k, k): v for k, v in record.items()}
        if "date" not in row or "close" not in row:
            raise ValueError("接口缺少日期或收盘字段")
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
        for key in ("open", "high", "low", "volume", "amount", "pct_chg"):
            value = finite(row.get(key))
            if key in ("volume", "amount") and value is not None and value < 0:
                value = None
            cleaned[key] = value
        out[day] = cleaned
    result = sorted(out.values(), key=lambda r: r["date"])
    if not result:
        raise ValueError("没有已收盘的有效行情")
    return result


def percentile(history, value, minimum=30):
    """Strict-less percentile against up to 250 PREVIOUS valid observations."""
    valid = [v for x in history if (v := finite(x)) is not None][-250:]
    value = finite(value)
    if len(valid) < minimum or value is None:
        return None, len(valid)
    return round(100 * sum(x < value for x in valid) / len(valid), 1), len(valid)


def analyze(raw, trend, basis):
    raw = normalize(raw)
    trend = normalize(trend)
    latest = raw[-1]
    if latest["date"] != trend[-1]["date"]:
        raise ValueError("报价与趋势序列的末日不一致，拒绝混算")
    closes = [r["close"] for r in trend]
    price_pct, price_n = percentile(closes[:-1], closes[-1])
    amount_pct, amount_n = percentile([r["amount"] for r in raw[:-1]], latest["amount"])
    result = {
        "date": latest["date"], "close": latest["close"], "pct_chg": latest["pct_chg"],
        "trend_close": closes[-1], "trend_basis": basis, "state": "UNKNOWN", "ma20": None,
        "deviation": None, "duration": None, "transition_date": None,
        "observed_since": None, "left_censored": True, "next_threshold": None,
        "price_percentile": price_pct, "price_samples": price_n,
        "amount_percentile": amount_pct, "amount_samples": amount_n,
        "history": [{"date": r["date"], "close": r["close"]} for r in trend[-60:]],
        "score": None, "score_parts": None,
    }
    if len(closes) < 20:
        return result
    states = []
    for i in range(19, len(closes)):
        average = fmean(closes[i - 19:i + 1])
        delta = closes[i] - average
        states.append("FLAT" if math.isclose(delta, 0, abs_tol=1e-10) else ("YES" if delta > 0 else "NO"))
    state = states[-1]
    duration = 1
    for previous in reversed(states[:-1]):
        if previous != state:
            break
        duration += 1
    start = len(trend) - duration
    ma = fmean(closes[-20:])
    censored = duration == len(states)
    deviation = (closes[-1] / ma - 1) * 100
    result.update({
        "state": state, "ma20": ma, "deviation": deviation, "duration": duration,
        "observed_since": trend[start]["date"], "left_censored": censored,
        "transition_date": None if censored else trend[start]["date"],
        # x == (last19 + x)/20 => x == mean(last19). Same adjustment basis only.
        "next_threshold": fmean(closes[-19:]),
    })
    # Explicit custom heuristic. Three observed factors only; NOT a five-factor valuation model.
    if price_pct is not None and amount_pct is not None and latest["pct_chg"] is not None:
        trend_score = (15 + (5 if 3 <= duration <= 15 else 0) + (5 if 2 <= deviation <= 8 else 0)) if state == "YES" else 0
        if state == "YES" and 1 <= latest["pct_chg"] <= 3 and 40 <= amount_pct <= 70:
            volume_score = 25
        elif state == "YES" and amount_pct > 85:
            volume_score = 15
        elif state == "NO" and latest["pct_chg"] < -1 and amount_pct < 30:
            volume_score = 10
        else:
            volume_score = 12
        location_score = 20 * (1 - price_pct / 100)
        result["score_parts"] = {"trend": trend_score, "volume_price": volume_score, "price_location": round(location_score, 2)}
        result["score"] = round((trend_score + volume_score + location_score) / 70 * 100, 1)
    return result
