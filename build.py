# -*- coding: utf-8 -*-
"""
板块量价雷达 V2 - 分析层（合并版）

模块：
1. 90 行业五维雷达：趋势 30 / 量价 25 / 资金 15 / 广度 15 / 波动 15（V2 修复口径保留）。
2. 公开标的：旧版 21 个宽基指数 + ETF 的 MA20 观察与规则分（启发式，非五维），
   数据来自 fetch_public.py 的真实抓取；缺失/缓存原样标注，不补造。
3. 本地持仓：仅 ETF，浏览器 localStorage，不上传；构建过程不读取任何持仓。

本版修复：
- 缺失资金或广度不再补默认分（原 7.5 / 9.5 => 17 分 / 50%），总分直接不可用并给出原因。
- 行级数据日期与状态；日期不一致或陈旧禁入综合评级。
- MA20 持续天数不含 19 日热身；持平有明确定义（±0.15%）；起点未知标 ≥N。
- 中位数用 statistics.median（偶数取中间两数均值）。
- ATR 用标准 True Range 公式，披露样本长度。
- 缩量 + 继续暴跌不再断言「止跌」，改为「低位缩量待确认」。
- 风险标签优先于多头持有；价格位置不叫估值；拥挤度注明只覆盖采集池。
- 模板对名称做 HTML 转义，JSON 禁止 NaN，</script> 不会截断脚本。
- 不读取任何 localStorage，不上传任何私人持仓。
"""
import datetime as dt
import json
import os
import statistics
import sys

import pandas as pd

import core_public
import fetch_public
import market_calendar as cal

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
OUT = os.path.join(BASE, "index.html")
HEALTH = os.path.join(BASE, "health.json")
MIN_BARS = 120
FLAT_BAND = 0.0015          # 收盘价与 MA20 差距在 ±0.15% 内视为「持平」
PCT_WINDOW = 250
RISK_LABELS = ("放量杀跌", "高位出货", "冲高回落", "缩量阴跌")
GOOD_LABELS = ("低位启动", "量价齐升", "温和放量")


# ---------------- 基础工具 ----------------
def pct_rank(s, v):
    s = pd.Series(s).dropna()
    if len(s) == 0 or v is None or pd.isna(v):
        return None
    return float((s <= v).mean() * 100)


def median(vals):
    vals = [float(v) for v in vals if v is not None and not pd.isna(v)]
    return statistics.median(vals) if vals else None


def trend_state(close, ma):
    if pd.isna(ma):
        return None
    band = abs(ma) * FLAT_BAND
    if close > ma + band:
        return "多头"
    if close < ma - band:
        return "空头"
    return "持平"


def states_series(close, ma20):
    out = []
    for c, m in zip(close.tolist(), ma20.tolist()):
        out.append(trend_state(c, m))
    return out


# ---------------- 量价标签 ----------------
def volume_label(a, a1, p, r1, r5, vr):
    """a=5日均额分位, a1=单日分位, p=价格位置, r1/r5=涨跌幅, vr=量比。"""
    boom = a >= 85 or (a1 >= 90 and vr >= 1.5)
    rising = 55 <= a < 85
    mild = 40 <= a < 55
    shrink = a < 40
    if boom and p <= 40 and r1 >= 2:
        return "低位启动", 25
    if (boom or rising) and r5 >= 2 and r1 > 0 and p < 85 and vr >= 1.15:
        return "量价齐升", 25
    if rising and r5 >= 0 and p < 60 and r1 > -1:
        return "温和放量", 20
    if boom and r1 <= -2.5 and r5 <= 0.5:
        return "放量杀跌", 0
    if (boom or rising) and r1 <= -2 and r5 > 0.5:
        return "冲高回落", 5
    if boom and p >= 70 and r5 < 3:
        return "高位出货", 0
    if shrink and r5 >= 2 and p >= 65:
        return "无量虚涨", 6
    if shrink and r5 <= -1.5:
        # 缩量仍在快速下跌时不能说「止跌」：抛压是否枯竭未确认
        if r5 <= -6 or r1 <= -3:
            return "缩量阴跌", 8
        if p <= 40:
            return "低位缩量待确认", 12
        return "缩量阴跌", 8
    if shrink and r5 >= 1.5:
        return "缩量反弹", 8
    if boom:
        return "量能异动", 12
    if mild:
        return "震荡", 10
    return "震荡", 10


# ---------------- 单板块分析 ----------------
def analyze(df):
    df = df.copy()
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce")
    df = df.dropna(subset=["日期"]).sort_values("日期")
    for c in ("收盘价", "最高价", "最低价", "成交额"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["收盘价", "成交额"]).reset_index(drop=True)

    info = {"bars": int(len(df)), "last_date": None, "dims": {}, "details": {}}
    if len(df):
        info["last_date"] = df["日期"].iloc[-1].strftime("%Y-%m-%d")
    if len(df) < MIN_BARS:
        info["status"] = "样本不足"
        info["status_note"] = f"日线仅 {len(df)} 行，需≥{MIN_BARS} 行"
        return info

    close, amt = df["收盘价"], df["成交额"]
    high, low = df["最高价"], df["最低价"]

    # ---- 趋势：MA20 ----
    ma20 = close.rolling(20).mean()
    states = states_series(close, ma20)
    st = states[-1]
    if st is None:
        info["status"] = "样本不足"
        info["status_note"] = "MA20 未形成"
        return info
    days = 0
    for s in reversed(states):
        if s == st:
            days += 1
        else:
            break
    lower_bound = (days >= len(states) - 19)   # 起始点仍在热身的第 19 根之前
    if st == "多头":
        s_trend = 30 if days <= 5 else (26 if days <= 30 else 22)
    elif st == "持平":
        s_trend = 16
    else:
        s_trend = 0

    # ---- 量能 ----
    amt5 = amt.rolling(5).mean()
    win5 = amt5.iloc[-PCT_WINDOW:]
    a = pct_rank(win5, amt5.iloc[-1])
    a1 = pct_rank(amt.iloc[-PCT_WINDOW:], amt.iloc[-1])
    base = amt.iloc[-21:-1].mean()
    vr = float(amt.iloc[-1] / base) if base and base > 0 else None

    # ---- 位置（不是估值）----
    w = close.iloc[-PCT_WINDOW:]
    lo, hi = float(w.min()), float(w.max())
    pos = float((close.iloc[-1] - lo) / (hi - lo) * 100) if hi > lo else 50.0

    # ---- 波动：标准 ATR ----
    prev = close.shift(1)
    tr = pd.concat([(high - low), (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    atr = tr.rolling(20).mean()
    atr_pct = atr / close * 100
    atr_series = atr_pct.dropna()
    atr_rank = pct_rank(atr_series.iloc[-PCT_WINDOW:], atr_pct.iloc[-1])

    ret1 = float(close.iloc[-1] / close.iloc[-2] - 1) * 100
    ret5 = float(close.iloc[-1] / close.iloc[-6] - 1) * 100 if len(close) > 6 else None

    info["dims"] = {"trend": s_trend, "vol_price": None, "flow": None,
                    "breadth": None, "volatility": None}
    info["details"] = {
        "trend_state": st, "trend_days": int(days), "trend_lower_bound": bool(lower_bound),
        "ma20": round(float(ma20.iloc[-1]), 2),
        "amt_pct": None if a is None else round(a), "amt_pct_1d": None if a1 is None else round(a1),
        "vol_ratio": None if vr is None else round(vr, 2),
        "pos": round(pos), "atr_rank": None if atr_rank is None else round(atr_rank),
        "atr_pct": None if pd.isna(atr_pct.iloc[-1]) else round(float(atr_pct.iloc[-1]), 2),
        "atr_sample": int(atr_series.iloc[-PCT_WINDOW:].shape[0]),
        "atr_window": 20,
        "ret1": round(ret1, 2), "ret5": None if ret5 is None else round(ret5, 2),
    }
    if atr_rank is not None:
        info["dims"]["volatility"] = round(15 * (1 - atr_rank / 100), 1)
    if a is not None:
        label, vp = volume_label(a, a1 if a1 is not None else a, pos, ret1,
                                 ret5 if ret5 is not None else 0.0, vr if vr else 1.0)
        info["details"]["label"] = label
        info["dims"]["vol_price"] = vp
    info["status"] = "ok"
    return info


# ---------------- 数据装载 ----------------
def _read_histories():
    sectors = {}
    for fn in sorted(os.listdir(DATA)):
        if not fn.endswith(".csv") or fn.startswith("_"):
            continue
        try:
            d = pd.read_csv(os.path.join(DATA, fn))
            if "日期" not in d.columns:
                continue
            sectors[fn[:-4]] = d
        except Exception:  # noqa: BLE001
            continue
    return sectors


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def load_flow(analysis_date):
    """返回 (flow_map, meta)。只有带日期且与分析日一致的资金流才算认证。"""
    path = os.path.join(DATA, "_flow.csv")
    meta = {"status": "missing", "date": None, "reason": "未找到 _flow.csv"}
    if not os.path.exists(path):
        return {}, meta
    try:
        f = pd.read_csv(path)
    except Exception as e:  # noqa: BLE001
        return {}, {"status": "unreadable", "date": None, "reason": str(e)[:80]}
    if "板块" not in f.columns:
        return {}, {"status": "invalid", "date": None, "reason": "缺少板块列"}
    if "日期" not in f.columns:
        return {}, {"status": "unverified", "date": None,
                    "reason": "旧缓存无日期字段，未认证，不参与评分"}
    f["日期"] = f["日期"].astype(str)
    dates = sorted(f["日期"].unique())
    if analysis_date not in dates:
        return {}, {"status": "stale", "date": dates[-1] if dates else None,
                    "reason": f"资金流日期 {dates[-1] if dates else '无'} 与分析日 {analysis_date} 不一致"}
    today = f[f["日期"] == analysis_date]
    if "取数时间" not in f.columns:
        return {}, {"status": "unverified", "date": analysis_date,
                    "reason": "缺少取数时间，未认证"}
    got = {}
    for _, r in today.iterrows():
        got[str(r["板块"])] = {k: (None if pd.isna(r.get(k)) else float(r.get(k)))
                               for k in ("net1", "net3", "net5", "net10")}
    return got, {"status": "ok", "date": analysis_date, "rows": len(got),
                 "fetched_at": str(today["取数时间"].iloc[0])}


def load_breadth(analysis_date):
    path = os.path.join(DATA, "_summary.csv")
    meta = {"status": "missing", "date": None, "reason": "未找到 _summary.csv"}
    if not os.path.exists(path):
        return {}, meta
    try:
        s = pd.read_csv(path)
    except Exception as e:  # noqa: BLE001
        return {}, {"status": "unreadable", "date": None, "reason": str(e)[:80]}
    if "日期" not in s.columns:
        return {}, {"status": "invalid", "date": None, "reason": "快照缺少日期列"}
    s["日期"] = s["日期"].astype(str)
    last = s["日期"].max()
    meta = {"status": "ok" if last == analysis_date else "stale", "date": last,
            "inferred": True,
            "reason": None if last == analysis_date else
            f"快照日期 {last} 与分析日 {analysis_date} 不一致"}
    got = {}
    for _, r in s[s["日期"] == analysis_date].iterrows():
        up = pd.to_numeric(r.get("上涨家数"), errors="coerce")
        dn = pd.to_numeric(r.get("下跌家数"), errors="coerce")
        if pd.isna(up) or pd.isna(dn) or (up + dn) <= 0:
            continue
        got[str(r["板块"])] = {"up": int(up), "down": int(dn),
                               "breadth": round(float(up) / float(up + dn) * 100, 1)}
    meta["rows"] = len(got)
    return got, meta


def build_pool(hist_names):
    uni = _read_json(os.path.join(DATA, "_universe.json"), {}) or {}
    names = [str(x) for x in uni.get("names", [])]
    pool = list(dict.fromkeys(names + list(hist_names)))
    return pool


def pick_analysis_date(histories):
    lasts = []
    for d in histories.values():
        try:
            lasts.append(pd.to_datetime(d["日期"], errors="coerce").max().date())
        except Exception:  # noqa: BLE001
            continue
    lasts = [d for d in lasts if d is not None and not pd.isna(d)]
    if not lasts:
        return None
    counts = {}
    for d in lasts:
        counts[d] = counts.get(d, 0) + 1
    main = max(counts, key=counts.get)
    if counts[main] / len(lasts) >= 0.6:
        return main
    return max(lasts)


def load_public_assets(analysis_date, assets_path=None, public_dir=None, status_path=None):
    """
    读取 21 个公开标的的本地 CSV 并计算。
    不补默认分：算不出来就是 None，quality 标记 ok/stale/cached/missing/invalid。
    """
    assets_path = assets_path or fetch_public.ASSETS_PATH
    public_dir = public_dir or os.path.join(DATA, "public")
    status_path = status_path or os.path.join(DATA, "_public_status.json")
    assets = core_public.load_assets(assets_path)
    status = _read_json(status_path, {}) or {}
    items = status.get("items") or {}
    ds = analysis_date.strftime("%Y-%m-%d") if analysis_date else None
    rows = []
    for a in assets:
        key = core_public.asset_id(a)
        st = items.get(key) or {}
        row = {"id": key, "kind": a["kind"], "code": a["code"], "name": a["name"],
               "quality": "missing", "quality_detail": "无数据", "error": st.get("error"),
               "date": None, "close": None, "pct_chg": None, "state": "UNKNOWN",
               "ma20": None, "deviation": None, "duration": None, "left_censored": True,
               "observed_since": None, "transition_date": None, "next_threshold": None,
               "price_percentile": None, "price_samples": 0,
               "amount_percentile": None, "amount_samples": 0,
               "score": None, "score_parts": None, "history": [], "trend_basis": None,
               "source": st.get("source")}
        path = os.path.join(public_dir, a["kind"] + "_" + a["code"] + ".csv")
        if not os.path.exists(path):
            rows.append(row)
            continue
        try:
            df = pd.read_csv(path)
            records = df.to_dict("records")
            data = core_public.normalize(records)
            m = core_public.analyze(data, basis="前复权" if "复权口径" in df.columns and
                                    str(df["复权口径"].iloc[-1]).startswith("前复权") else "日线")
            row.update(m)
            fetched_status = st.get("status")
            if fetched_status == "ok":
                row["quality"] = "ok"
                row["quality_detail"] = (
                    "目标日缓存（已校验）" if st.get("source") == "本地缓存"
                    else "本次获取")
            elif fetched_status == "stale":
                row["quality"] = "stale"
                row["quality_detail"] = "日期滞后"
            elif fetched_status in ("cached", "missing") or not fetched_status:
                row["quality"] = "cached"
                row["quality_detail"] = ("已是最新（缓存）"
                                         if row["date"] == status.get("target_date")
                                         else "缓存 / 更新失败")
            if ds and row["date"] and row["date"] < ds and row["quality"] == "ok":
                row["quality"] = "stale"
                row["quality_detail"] = f"日期滞后（{row['date']}）"
            row["error"] = None if row["quality"] in ("ok", "cached") else st.get("error")
        except Exception as e:  # noqa: BLE001
            row["quality"] = "invalid"
            row["error"] = str(e)[:100]
        rows.append(row)
    meta = {"target_date": status.get("target_date"), "fetched_at": status.get("fetched_at"),
            "ok": sum(1 for r in rows if r["quality"] == "ok"),
            "stale": sum(1 for r in rows if r["quality"] == "stale"),
            "cached": sum(1 for r in rows if r["quality"] == "cached"),
            "verified": sum(1 for r in rows if r["quality"] == "ok"
                            and "已校验" in (r["quality_detail"] or "")),
            "missing": sum(1 for r in rows if r["quality"] in ("missing", "invalid")),
            "scored": sum(1 for r in rows if r["score"] is not None),
            "count": len(rows)}
    return rows, meta


def main():
    histories = _read_histories()
    if not histories:
        raise SystemExit("没有日线数据：请先运行 fetch.py，或确认 data/ 下有板块 CSV")
    analysis_date = pick_analysis_date(histories)
    ds = analysis_date.strftime("%Y-%m-%d")
    pool = build_pool(list(histories.keys()))
    flow, flow_meta = load_flow(ds)
    breadth, breadth_meta = load_breadth(ds)
    status_file = _read_json(os.path.join(DATA, "_status.json"), {}) or {}
    # 期望交易日（fetch 写入）。数据源当日 K 线未更新时 ds < expected，属可预期 stale。
    expected = str(status_file.get("expected_trade_date") or "")
    stale_source = bool(expected and ds < expected)

    # ---- 采集池成交额（仅限采集到的板块，不是全市场）----
    amt_panel = pd.DataFrame({
        k: pd.to_numeric(v.set_index(pd.to_datetime(v["日期"], errors="coerce"))["成交额"],
                         errors="coerce")
        for k, v in histories.items()
    })
    total_amt = amt_panel.sum(axis=1, min_count=5)
    pool_size = int(amt_panel.shape[1])

    rows = []
    for name in pool:
        df = histories.get(name)
        base = {"name": name, "score": None, "advice": "数据不足",
                "parts": {"trend": None, "vol_price": None, "flow": None,
                          "breadth": None, "volatility": None},
                "missing": [], "label": None, "breadth": None, "breadth_date": None,
                "net1": None, "net5": None, "flow_date": flow_meta.get("date"),
                "data_date": None, "data_status": "无日线缓存",
                "status_note": "未采集到该板块日线", "trend_state": None,
                "trend_days": None, "trend_lower_bound": False,
                "amt_pct": None, "pos": None, "atr_rank": None, "atr_sample": None,
                "ret1": None, "ret5": None, "vol_ratio": None}
        if df is None:
            rows.append(base)
            continue
        try:
            info = analyze(df)
        except Exception as e:  # noqa: BLE001
            base["data_status"] = "计算失败"
            base["status_note"] = str(e)[:80]
            rows.append(base)
            continue

        base["data_date"] = info["last_date"]
        base["status_note"] = info.get("status_note")
        d = info.get("details", {})
        base.update({"label": d.get("label"), "trend_state": d.get("trend_state"),
                     "trend_days": d.get("trend_days"),
                     "trend_lower_bound": d.get("trend_lower_bound", False),
                     "amt_pct": d.get("amt_pct"), "pos": d.get("pos"),
                     "atr_rank": d.get("atr_rank"), "atr_sample": d.get("atr_sample"),
                     "ret1": d.get("ret1"), "ret5": d.get("ret5"),
                     "vol_ratio": d.get("vol_ratio"),
                     "bars": info.get("bars")})
        if info.get("status") != "ok":
            base["data_status"] = info.get("status", "不可用")
            rows.append(base)
            continue

        base["data_status"] = ("日期滞后" if stale_source else
                               ("当日" if info["last_date"] == ds else "日期滞后"))
        parts = dict(info["dims"])

        # ---- 资金：来源定义的行业净流（不是机构身份证明）----
        fl = flow.get(name)
        if fl is None:
            base["missing"].append("资金流缺失" if flow_meta["status"] == "ok"
                                   else f"资金流不可用（{flow_meta['reason']}）")
        else:
            net5, net1 = fl.get("net5"), fl.get("net1")
            base["net5"], base["net1"] = net5, net1
            amt5_yi = float(pd.to_numeric(df["成交额"], errors="coerce").iloc[-5:].mean() / 1e8)
            if net5 is None or amt5_yi <= 0:
                base["missing"].append("资金净额为空")
            else:
                ratio = max(-6.0, min(6.0, net5 / (amt5_yi * 5) * 100))
                parts["flow"] = round(max(0.0, min(15.0, 7.5 + ratio * 1.6)), 1)

        # ---- 广度：up/(up+down)，不含平盘，非全成分股 ----
        bd = breadth.get(name)
        if bd is None:
            base["missing"].append(f"广度不可用（{breadth_meta['reason'] or '缺该板块快照'}）")
        else:
            base["breadth"] = bd["breadth"]
            base["breadth_date"] = breadth_meta.get("date")
            parts["breadth"] = round(max(0.0, min(15.0, (bd["breadth"] - 25) / 50 * 15 + 2)), 1)

        base["parts"] = parts
        missing = [k for k, v in (("趋势", parts["trend"]), ("量价", parts["vol_price"]),
                                  ("资金", parts["flow"]), ("广度", parts["breadth"]),
                                  ("波动", parts["volatility"])) if v is None]
        if missing:
            base["missing"].append("缺：" + "/".join(missing))
        if info["last_date"] != ds:
            base["missing"].append(f"日线日期 {info['last_date']} ≠ 分析日 {ds}")

        # ---- 总分：五维齐备且日期一致才可用 ----
        score = None
        if not missing and info["last_date"] == ds:
            score = round(sum(parts.values()), 1)
        base["score"] = score

        # ---- 建议：风险标签优先 ----
        label = base["label"]
        st = base["trend_state"]
        if score is None:
            base["advice"] = "数据不足"
            if stale_source:
                base["status_note"] = (f"数据源当日 K 线尚未更新：按 {ds} 上一有效快照展示，"
                                       "资金/广度未对齐本日，暂不评分（不补假数据）")
            elif not base["status_note"]:
                base["status_note"] = "数据不完整，综合评分不可用"
        elif label in RISK_LABELS:
            base["advice"] = "回避"
        elif st == "多头":
            if label in GOOD_LABELS and score >= 70:
                base["advice"] = "重点配置"
            elif label in GOOD_LABELS:
                base["advice"] = "可参与"
            else:
                base["advice"] = "持有观察"
        else:
            net5 = base["net5"] or 0
            if label == "低位缩量待确认" and net5 > 0:
                base["advice"] = "等转多"
            elif score >= 60:
                base["advice"] = "等转多"
            else:
                base["advice"] = "观望"

        reason = []
        reason.append(f"{st}{info['details']['trend_days']}天" if st else "趋势未知")
        if label:
            reason.append(label)
        if base["net5"] is not None:
            reason.append(f"行业净流5日{base['net5']:+.0f}亿")
        if base["breadth"] is not None:
            reason.append(f"广度{base['breadth']:.0f}%")
        base["reason"] = " · ".join(reason)
        rows.append(base)

    PRI = {"重点配置": 0, "可参与": 1, "等转多": 2, "回避": 3, "持有观察": 4,
           "观望": 5, "数据不足": 6}
    rows.sort(key=lambda r: (PRI[r["advice"]], -(r["score"] if r["score"] is not None else -1),
                             r["name"]))

    # ---- 概览 ----
    scored = [r for r in rows if r["score"] is not None]
    rets = [r["ret1"] for r in rows if r["ret1"] is not None]
    med = median(rets)
    yes = sum(1 for r in rows if r["trend_state"] == "多头")
    amts = [r["amt_pct"] for r in rows if r["amt_pct"] is not None]
    amed = median(amts)
    atrs = [r["atr_rank"] for r in rows if r["atr_rank"] is not None]
    amed_atr = median(atrs)
    missing_rows = [r for r in rows if r["score"] is None]

    tone = "涨跌分化" if med is None else ("普跌" if med <= -2 else ("普涨" if med >= 2 else "涨跌分化"))
    vt = "量能未知" if amed is None else ("缩量" if amed < 40 else ("放量" if amed >= 70 else "量能平稳"))
    bits = [f"采集池 {len(rows)} 个行业（{tone}，{vt}）"]
    if med is not None:
        bits.append(f"涨跌中位数 {med:+.2f}%")
    bits.append(f"{yes}/{len(rows)} 个行业站上 20 日线")
    if amed_atr is not None:
        bits.append(f"波动中位分位 {amed_atr:.0f}%")
    if missing_rows and stale_source:
        bits.append(f"数据源尚未更新（期望 {expected}），按 {ds} 快照展示，"
                    f"{len(missing_rows)} 个行业本日不评分")
    elif missing_rows:
        bits.append(f"{len(missing_rows)} 个行业评分不可用")
    summary = " ・ ".join(bits)

    integrity_problems = list(status_file.get("problems") or [])
    stale_notes = list(status_file.get("stale_notes") or [])
    if missing_rows and not stale_source:
        integrity_problems.append(f"{len(missing_rows)} 个行业综合评分不可用")
    if stale_source:
        stale_notes.append(f"日线最新交易日 {ds} ≠ 期望 {expected}（数据源当日 K 线尚未更新）")
        stale_notes.append(f"按 {ds} 上一有效快照展示；{len(missing_rows)} 个行业本日不评分，未使用假数据")
    integrity = ("incomplete" if integrity_problems else
                 ("stale" if stale_notes else "complete"))

    # ---- 数据来源披露：缓存 ≠ 本轮网络采集 ----
    hs = status_file.get("histories") or {}
    hist_ok, hist_skip = int(hs.get("ok") or 0), int(hs.get("skipped") or 0)
    if hist_ok > 0:
        hist_source = f"本轮网络采集（更新 {hist_ok} 个板块）"
    elif hist_skip > 0:
        hist_source = f"本地缓存（{hist_skip} 个板块已是最新，本次未重抓）"
    else:
        hist_source = "本地缓存（无 _status.json 记录）"
    sources = {
        "history": hist_source,
        "history_run_at": hs.get("fetched_at"),
        "flow": (f"{flow_meta.get('fetched_at')} 取数（日期依交易日历推定）"
                 if flow_meta.get("fetched_at") else flow_meta.get("reason")),
        "breadth": (f"{breadth_meta.get('date')} 快照（日期推定）"
                    if breadth_meta.get("date") else breadth_meta.get("reason")),
        "status_file": "data/_status.json" if status_file else None,
    }

    public_rows, public_meta = load_public_assets(analysis_date)
    sources["public_assets"] = (
        f"{public_meta.get('fetched_at') or '未取数'}（本次获取 {public_meta['ok']}，"
        f"滞后 {public_meta['stale']}，缓存 {public_meta['cached']}，缺失 {public_meta['missing']}）"
    )

    payload = {
        "date": ds,
        "generated": cal.now_sh().strftime("%Y-%m-%d %H:%M"),
        "summary": summary,
        "integrity": integrity,
        "stale": integrity == "stale",
        "expected_date": expected or None,
        "problems": integrity_problems[:6],
        "stale_notes": stale_notes[:6],
        "coverage": {"pool": len(rows), "scored": len(scored),
                     "amt_pool": pool_size,
                     "flow": flow_meta, "breadth": breadth_meta},
        "sources": sources,
        "portfolio_local": True,
        "assets": public_rows,
        "public_meta": public_meta,
        "rows": rows,
    }
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    data = data.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    try:
        with open(os.path.join(BASE, "web", "portfolio.js"), encoding="utf-8") as f:
            portfolio_js = f.read()
    except OSError:
        portfolio_js = ""
    html = TEMPLATE.replace("__DATA__", data).replace("__PORTFOLIO_JS__", portfolio_js)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(html)
    os.replace(tmp, OUT)

    health = {
        "app": "sector-radar",
        "version": "v2-merged",
        "v2": True,
        "generated_at": cal.now_sh().strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "ok": integrity in ("complete", "stale"),
        "status": integrity,
        "stale": integrity == "stale",
        "integrity": integrity,
        "data_date": ds,
        "data_date_inferred": True,
        "industry_count": len(rows),
        "sectors": len(rows),
        "scored": len(scored),
        "missing_rows": len(missing_rows),
        "public_asset_count": len(public_rows),
        "public_assets_ok": public_meta["ok"],
        "public_assets_verified": public_meta.get("verified", 0),
        "public_assets_stale": public_meta["stale"],
        "public_assets_cached": public_meta["cached"],
        "public_assets_missing": public_meta["missing"],
        "public_assets_available": sum(
            1 for r in public_rows if r["quality"] not in ("missing", "invalid")),
        "portfolio_local": True,
        "flow_status": flow_meta["status"],
        "breadth_status": breadth_meta["status"],
        "problems": integrity_problems[:6],
        "stale_notes": stale_notes[:6],
        "expected_date": expected or None,
    }
    with open(HEALTH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(health, f, ensure_ascii=False, indent=1)
    os.replace(HEALTH + ".tmp", HEALTH)

    print(f"已生成 {OUT}：{len(rows)} 个行业，可评分 {len(scored)}，数据日 {ds}")
    print(summary)
    from collections import Counter
    print(dict(Counter(r["advice"] for r in rows)))
    if integrity == "stale":
        print("数据源尚未更新（可预期 stale）：", stale_notes[:6])
    elif integrity_problems:
        print("数据不完整：", integrity_problems[:6])
    return 0


TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>板块量价雷达 V2</title>
<style>
  :root{--bg:#f5f6f8;--card:#fff;--line:#e8eaed;--txt:#1a1d21;--sub:#6b7280;
    --up:#d93025;--down:#0b8043;--opp:#1668dc;--risk:#d97706;}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--txt);font-size:14px;line-height:1.6;
    font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
    -webkit-font-smoothing:antialiased}
  .wrap{max-width:1420px;margin:0 auto;padding:28px 20px 60px}
  h1{font-size:22px;margin:0 0 10px;letter-spacing:-.3px}
  .brief{font-size:14.5px;color:#2b3038;background:#fff;border:1px solid var(--line);
    border-left:3px solid #1a1d21;border-radius:0 10px 10px 0;padding:11px 15px;margin-bottom:10px}
  .meta{color:var(--sub);font-size:13px;margin-bottom:8px}
  .meta b{color:var(--txt);font-weight:600}
  .badge{display:inline-block;padding:1px 8px;border-radius:20px;font-size:12px;margin-left:4px}
  .b-ok{background:#e9f6ee;color:#0b8043;border:1px solid #cfe9d9}
  .b-warn{background:#fff7ed;color:#b45309;border:1px solid #fdeacd}
  .notice{display:none;margin:0 0 16px;padding:10px 14px;border-radius:10px;font-size:13px;
    background:#fffbeb;border:1px solid #f7ecc8;color:#7c5c00}
  .notice.show{display:block}

  .cards{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-bottom:24px;align-items:start}
  .card{background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px 18px}
  .card h3{margin:0 0 3px;font-size:13px;font-weight:600;display:flex;align-items:center;gap:7px}
  .dot{width:7px;height:7px;border-radius:50%;display:inline-block}
  .card .hint{color:var(--sub);font-size:12px;margin-bottom:9px}
  .card ul{margin:0;padding:0;list-style:none}
  .card li{padding:6px 0;border-top:1px dashed var(--line);font-size:13.5px;
    display:flex;justify-content:space-between;gap:10px;align-items:baseline}
  .card li:first-child{border-top:none}
  .card li .n{color:var(--sub);font-size:12px;white-space:nowrap}
  .card li em{font-style:normal;color:#8b9199;font-size:11.5px;margin-left:5px}
  .empty{color:#c2c6cc;font-size:13px}

  .toolbar{display:flex;gap:8px;margin-bottom:12px;flex-wrap:wrap;align-items:center}
  button{background:#fff;border:1px solid var(--line);color:var(--sub);padding:6px 14px;
    border-radius:8px;cursor:pointer;font-size:13px;font-family:inherit;transition:.15s}
  button:hover{border-color:#c9ccd1}
  button.on{background:var(--txt);color:#fff;border-color:var(--txt)}
  .count{margin-left:auto;color:var(--sub);font-size:12.5px}

  .tablewrap{background:#fff;border:1px solid var(--line);border-radius:12px;overflow:auto}
  table{width:100%;border-collapse:collapse}
  th{text-align:left;font-weight:500;color:var(--sub);font-size:12px;padding:11px 10px;
    background:#fafbfc;border-bottom:1px solid var(--line);white-space:nowrap}
  td{padding:10px;border-bottom:1px solid #f2f3f5;vertical-align:middle}
  tr:last-child td{border-bottom:none}
  tbody tr:hover{background:#fbfcfd}
  .sname{font-weight:600;white-space:nowrap}
  .rs{font-size:11.5px;color:#9aa1ab;font-weight:400;margin-top:1px;white-space:nowrap}
  .num{font-variant-numeric:tabular-nums;white-space:nowrap}
  .up{color:var(--up)}.down{color:var(--down)}.flat{color:var(--sub)}

  .trend{display:inline-flex;align-items:center;gap:5px;font-size:12.5px;white-space:nowrap}
  .trend i{width:6px;height:6px;border-radius:50%;display:inline-block}
  .ty{color:#0b8043}.tn{color:#9aa1ab}.tf{color:#8b6b00}

  .bar{position:relative;height:6px;background:#eef0f3;border-radius:3px;width:60px;
    display:inline-block;vertical-align:middle}
  .bar i{position:absolute;left:0;top:0;bottom:0;border-radius:3px;display:block}
  .barwrap{display:flex;align-items:center;gap:6px}
  .barwrap em{font-style:normal;font-size:11.5px;color:var(--sub);
    font-variant-numeric:tabular-nums;width:24px}

  .sc{font-weight:700;font-variant-numeric:tabular-nums;font-size:15px}
  .sc.hi{color:#1668dc}.sc.mid{color:#4b5563}.sc.lo{color:#b0b6bd}
  .na{color:#c2c6cc}
  .date{font-size:11.5px;color:#9aa1ab;white-space:nowrap}
  .st{font-size:11px;padding:1px 7px;border-radius:20px;white-space:nowrap;
    background:#f4f5f7;color:#8b9199;border:1px solid #ebedf0;display:inline-block}
  .st.bad{background:#fff7ed;color:#b45309;border-color:#fdeacd}
  .parts{font-size:11px;color:#7b828c;font-variant-numeric:tabular-nums;white-space:nowrap}
  .parts b{color:#3f464f;font-weight:600}
  .miss{color:#b45309}

  .tag{display:inline-block;padding:2px 10px;border-radius:20px;font-size:12px;white-space:nowrap}
  .a-buy{color:#fff;background:#1668dc}
  .a-join{color:#1668dc;background:#eff5ff;border:1px solid #dbe8ff}
  .a-hold{color:#8b9199;background:#f4f5f7;border:1px solid #ebedf0}
  .a-wait{color:#7c5c00;background:#fff9e8;border:1px solid #f7ecc8}
  .a-avoid{color:#d97706;background:#fff7ed;border:1px solid #fdeacd}
  .a-na{color:#8b9199;background:#f4f5f7;border:1px dashed #dcdfe4}

  details{margin-top:26px;background:#fff;border:1px solid var(--line);
    border-radius:12px;padding:14px 18px}
  summary{cursor:pointer;color:var(--sub);font-size:13px;font-weight:500}
  details p{color:#5b6169;font-size:13px;margin:10px 0 0;line-height:1.75}
  details b{color:var(--txt)}

  h2.sec{font-size:18px;margin:34px 0 4px;letter-spacing:-.2px}
  .secnote{color:var(--sub);font-size:12.5px;margin:0 0 12px}
  .spark{width:100px;height:30px;display:block}
  .spark polyline{fill:none;stroke:#8b93a1;stroke-width:1.6;stroke-linejoin:round}
  .pj-up{color:var(--up)}.pj-down{color:var(--down)}
  .portform{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;margin:14px 0 10px}
  .portform label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--sub)}
  .portform select,.portform input{padding:7px 10px;border:1px solid var(--line);border-radius:8px;
    font-size:13px;font-family:inherit;background:#fff;color:var(--txt);min-width:150px}
  .pj-btn{background:var(--txt);border:1px solid var(--txt);color:#fff;padding:7px 16px;
    border-radius:8px;cursor:pointer;font-size:13px;font-family:inherit}
  .pj-secondary{background:#fff;color:var(--sub);border-color:var(--line)}
  .summary{background:#fafbfc;border:1px dashed var(--line);border-radius:10px;
    padding:10px 14px;margin:10px 0 14px;font-size:13px;color:#3f464f}
  #form-message{color:var(--sub);font-size:12.5px;min-height:18px;margin:6px 0}
  @media(max-width:980px){.cards{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>板块量价雷达 V2</h1>
    <div class="brief" id="sum"></div>
    <div class="meta">数据日期 <b id="d"></b><span class="badge b-warn" id="di">推定</span>
      ・ 覆盖 <b id="c"></b> 个行业 ・ 可评分 <b id="sc"></b> ・ 生成于 <span id="g"></span>
      <span class="badge" id="integ"></span></div>
    <div class="meta" id="src" style="font-size:12px"></div>
    <div class="notice" id="notice"></div>
  </header>

  <div class="cards">
    <div class="card">
      <h3><i class="dot" style="background:#1668dc"></i>今天可以动手</h3>
      <div class="hint">趋势向上，且量价资金共振</div>
      <ul id="l-buy"></ul>
    </div>
    <div class="card">
      <h3><i class="dot" style="background:#d97706"></i>今天要躲开</h3>
      <div class="hint">放量下跌、高位派发、冲高回落</div>
      <ul id="l-avoid"></ul>
    </div>
    <div class="card">
      <h3><i class="dot" style="background:#c9a227"></i>等它转多</h3>
      <div class="hint">低位缩量，趋势还没确认</div>
      <ul id="l-wait"></ul>
    </div>
  </div>

  <div class="toolbar" id="ind-filter">
    <button class="on" data-f="all">全部</button>
    <button data-f="buy">可动手</button>
    <button data-f="wait">等转多</button>
    <button data-f="avoid">要躲开</button>
    <button data-f="trend">站上20日线</button>
    <button data-f="gap">数据不足</button>
    <span class="count" id="count"></span>
  </div>

  <div class="tablewrap">
    <table>
      <thead><tr>
        <th>板块 / 依据</th><th>今日</th><th>数据日</th><th>趋势</th><th>量能</th>
        <th>位置*</th><th>行业净流5日</th><th>广度</th><th>五维分项</th><th>评分</th><th>建议</th>
      </tr></thead>
      <tbody id="tb"></tbody>
    </table>
  </div>

  <h2 class="sec">公开标的 · 宽基指数与 ETF</h2>
  <p class="secnote" id="pub-note">旧版 21 个公开标的（9 个宽基指数 + 12 个 ETF）。MA20 观察与规则分是启发式，不是五维评级；没有行情的标的一律显示缺失，不用固定数字填充。</p>
  <div class="toolbar" id="pub-filter">
    <button class="on" data-pf="all">全部</button>
    <button data-pf="index">宽基指数</button>
    <button data-pf="etf">ETF</button>
    <span class="count" id="pub-count"></span>
  </div>
  <div class="tablewrap">
    <table>
      <thead><tr>
        <th>标的 / 代码</th><th>行情日 / 质量</th><th>收盘</th><th>日涨跌</th><th>MA20 状态</th>
        <th>趋势 MA20</th><th>偏离率</th><th>持续交易日</th><th>规则分 / 100</th>
        <th>价格 / 成交额分位</th><th>近60条趋势</th>
      </tr></thead>
      <tbody id="pub-tb"></tbody>
    </table>
  </div>

  <h2 class="sec">我的本地持仓（仅 ETF）</h2>
  <p class="secnote">只保存在当前浏览器的 localStorage，不上传、不写入构建产物。换设备、无痕模式或清理站点数据后可能不可用；同一浏览器档案的其他使用者可能读取；同域名的其他网页脚本也可能访问，不是加密保险箱。</p>
  <form class="portform" id="position-form">
    <label>标的<select id="asset" required></select></label>
    <label>每份成本（元）<input id="cost" type="number" min="0.000001" step="any" required></label>
    <label>持有份数<input id="quantity" type="number" min="0.000001" step="any" required></label>
    <button type="submit" class="pj-btn">保存 / 更新本地持仓</button>
  </form>
  <p class="secnote">只可选择公开池中的 ETF；指数不是可直接持有的基金。不会根据持仓向任何服务器发请求。</p>
  <p id="form-message" role="status"></p>
  <div id="portfolio-summary" class="summary"></div>
  <div class="tablewrap">
    <table>
      <thead><tr>
        <th>标的</th><th>成本 / 份数</th><th>报价 / 日期</th><th>估算市值</th>
        <th>浮动盈亏</th><th>收益率</th><th>操作</th>
      </tr></thead>
      <tbody id="positions"></tbody>
    </table>
  </div>
  <p style="margin-top:12px"><button id="clear" class="pj-btn pj-secondary" type="button">清空本地持仓</button></p>
  <p class="secnote">按份数计算市值与成本，不用仓位比例冒充账户收益。未计现金、费用、分红、拆并份额及已实现盈亏；无有效报价的持仓不纳入估算；行情日期不同则不汇总。</p>

  <details>
    <summary>这五列背后的逻辑（点开）</summary>
    <p><b>趋势 = 20 日均线。</b>收盘价高于 MA20 超过 0.15% 记为多头，低于 0.15% 记为空头，之间记为持平。后面数字是同一状态连续天数，已剔除 MA20 形成前的 19 根热身；若连续段一直回溯到首根有效 MA20，会标「≥」表示真实起点未知。</p>
    <p><b>量能温度。</b>5 日均成交额在过去一年（最多 250 个交易日）的分位。低于 40 叫缩量，高于 85 叫爆量。关键不是大小本身，而是「在什么位置放量」。</p>
    <p><b>位置*（不是估值）。</b>现价在近一年最高最低之间的相对位置，0 是区间最低、100 是最高。免费数据源没有稳定的 90 行业 PE/PB 历史分位，所以这里只描述价格位置，不代表贵或便宜。</p>
    <p><b>行业净流5日。</b>同花顺行业板块「净额」字段（亿元），是数据源自己定义的行业资金净流入额，不等于、也不能证明是「主力」或「机构」的钱。</p>
    <p><b>广度。</b>板块内上涨家数 ÷（上涨 + 下跌），<b>不含平盘</b>，也不是全部成分股口径；快照日期会一并标出。</p>
    <p><b>评分。</b>趋势 30 + 量价 25 + 资金 15 + 广度 15 + 波动 15，满分 100。波动按 ATR20 占收盘价的百分位计算，越低分越高，样本长度见下。</p>
    <p><b>数据不足就不给分。</b>资金、广度、日线日期任一项缺失或与分析日不一致时，总分为空并显示「数据不足」，不会用默认分补齐，也不会给出「重点配置 / 可参与」。</p>
    <p><b>拥挤度只在采集池内比较。</b>成交额占比的分母是本次实际采集到的行业集合，不是全市场，跨池比较没有意义。</p>
    <p><b>公开标的的规则分。</b>趋势 25 + 量价 25 + 价格位置 20，归一到 100，是旧版启发式，不是五维评级。价格/成交额分位基于此前最多 250 个观测、至少 30 个样本；没有成交额（如新浪 ETF 源）就不显示成交额分位，不估算。</p>
    <p style="color:#8b9199;margin-top:14px">本页面只做量价关系的客观统计，不预测涨跌，不构成投资建议。行业雷达不读取 localStorage；本地持仓仅保存在你当前浏览器的 localStorage，页面不会上传，构建产物与 health.json 也不包含任何持仓。若行情接口失败，页面显示「缺失 / 缓存 / 日期滞后」，不会用固定或假数据补位。</p>
  </details>
</div>

<script>
const D = __DATA__;
const $ = id => document.getElementById(id);
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => (
  {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

$('sum').textContent = D.summary;
$('d').textContent = D.date;
$('c').textContent = D.coverage.pool;
$('sc').textContent = D.coverage.scored;
$('g').textContent = D.generated;
$('di').textContent = '日期推定';
$('di').title = '快照源无日期字段，按交易日历 + 日线锚定推定；资金流接口亦无日期';
$('src').textContent = '数据来源：日线 ' + D.sources.history +
  ' ・ 资金 ' + (D.sources.flow || '缺失') +
  ' ・ 广度 ' + (D.sources.breadth || '缺失') +
  ' ・ 公开标的 ' + (D.sources.public_assets || '缺失');

const ig = $('integ');
if (D.integrity === 'complete') {
  ig.className = 'badge b-ok'; ig.textContent = '数据完整';
} else if (D.integrity === 'stale') {
  ig.className = 'badge b-warn'; ig.textContent = '数据源未更新（按上一交易日快照）';
  $('notice').className = 'notice show';
  $('notice').textContent = '数据源当日 K 线尚未更新：' +
    ((D.stale_notes && D.stale_notes.length) ? D.stale_notes.join('；') : '按上一有效快照展示') +
    '。趋势、量价、位置按上一交易日快照如实展示；资金/广度未对齐本日，所以本日不给综合评分，'
    + '也不给「重点配置 / 可参与」，不用假数据补今天。';
} else {
  ig.className = 'badge b-warn'; ig.textContent = '数据不完整';
  $('notice').className = 'notice show';
  $('notice').textContent = '数据不完整：' + (D.problems.join('；') || '部分维度缺失') +
    '。缺失维度的行业不给综合评分，也不给「重点配置 / 可参与」。';
}

const fmt = v => v == null ? '—' : ((v > 0 ? '+' : '') + Number(v).toFixed(2) + '%');
const cls = v => v == null ? 'flat' : (v > 0.005 ? 'up' : (v < -0.005 ? 'down' : 'flat'));
const barColor = p => p >= 85 ? '#d97706' : (p >= 40 ? '#1668dc' : '#b6bcc4');
const bar = (p, c) => p == null ? '<span class="na">—</span>' :
  `<div class="barwrap"><div class="bar"><i style="width:${Math.max(3, Math.min(100, p))}%;background:${c}"></i></div><em>${p}</em></div>`;
const ADV = {"重点配置":"a-buy","可参与":"a-join","持有观察":"a-hold","等转多":"a-wait",
             "回避":"a-avoid","观望":"a-hold","数据不足":"a-na"};

function listOf(fn, max) {
  const l = D.rows.filter(fn).slice(0, max);
  if (!l.length) return '<li class="empty">今天无</li>';
  return l.map(r => `<li><span><b>${esc(r.name)}</b><em>${esc(r.label || '')}</em></span>` +
    `<span class="n">${r.score == null ? '—' : r.score.toFixed(0) + ' 分'}</span></li>`).join('');
}
$('l-buy').innerHTML = listOf(r => r.advice === '重点配置' || r.advice === '可参与', 3);
$('l-avoid').innerHTML = listOf(r => r.advice === '回避', 3);
$('l-wait').innerHTML = listOf(r => r.advice === '等转多', 3);

const DIM = [
  ['trend', '趋势', 30], ['vol_price', '量价', 25], ['flow', '资金', 15],
  ['breadth', '广度', 15], ['volatility', '波动', 15]
];
function partsCell(r) {
  const seg = DIM.map(([k, label, max]) => {
    const v = r.parts[k];
    return v == null
      ? `<span class="miss" title="${label}缺失">${label}—</span>`
      : `<span title="${label} ${v}/${max}">${v}</span>`;
  });
  const tip = DIM.map(([k, label, max]) => `${label} ${r.parts[k] == null ? '缺失' : r.parts[k] + '/' + max}`).join('  ');
  return `<div class="parts" title="${esc(tip)}"><b>${seg.join('·')}</b></div>`;
}
function trendCell(r) {
  if (!r.trend_state) return '<span class="na">—</span>';
  const c = r.trend_state === '多头' ? 'ty' : (r.trend_state === '持平' ? 'tf' : 'tn');
  const col = r.trend_state === '多头' ? '#0b8043' : (r.trend_state === '持平' ? '#c9a227' : '#c9ccd1');
  const n = (r.trend_lower_bound ? '≥' : '') + r.trend_days;
  return `<span class="trend ${c}"><i style="background:${col}"></i>${esc(r.trend_state)} ${n}天</span>`;
}

function render(f) {
  let rows = D.rows;
  if (f === 'buy') rows = rows.filter(r => r.advice === '重点配置' || r.advice === '可参与');
  else if (f === 'wait') rows = rows.filter(r => r.advice === '等转多');
  else if (f === 'avoid') rows = rows.filter(r => r.advice === '回避');
  else if (f === 'trend') rows = rows.filter(r => r.trend_state === '多头');
  else if (f === 'gap') rows = rows.filter(r => r.score == null);
  $('count').textContent = `共 ${rows.length} 个`;
  const tb = $('tb');
  if (!rows.length) {
    tb.innerHTML = '<tr><td colspan="11" style="color:#c2c6cc;text-align:center;padding:34px">这一类今天没有板块</td></tr>';
    return;
  }
  tb.innerHTML = rows.map(r => `<tr>
    <td><div class="sname">${esc(r.name)}</div><div class="rs">${esc(r.reason || r.status_note || '')}</div></td>
    <td class="num ${cls(r.ret1)}">${fmt(r.ret1)}</td>
    <td><div class="date">${esc(r.data_date || '—')}</div>
      <span class="st ${r.data_status === '当日' ? '' : 'bad'}" title="${esc(r.status_note || '')}">${esc(r.data_status)}</span></td>
    <td>${trendCell(r)}</td>
    <td>${bar(r.amt_pct, barColor(r.amt_pct))}</td>
    <td>${bar(r.pos, '#8b93a1')}</td>
    <td class="num ${cls(r.net5)}">${r.net5 == null ? '—' :
      (Math.abs(r.net5) < 0.5 ? '0亿' : ((r.net5 > 0 ? '+' : '') + r.net5.toFixed(0) + '亿'))}</td>
    <td class="num ${r.breadth == null ? 'flat' : (r.breadth >= 60 ? 'up' : (r.breadth <= 35 ? 'down' : 'flat'))}">
      ${r.breadth == null ? '—' : Number(r.breadth).toFixed(0) + '%'}</td>
    <td>${partsCell(r)}</td>
    <td><span class="sc ${r.score == null ? 'lo' : (r.score >= 72 ? 'hi' : (r.score >= 55 ? 'mid' : 'lo'))}">${r.score == null ? '—' : r.score.toFixed(0)}</span></td>
    <td><span class="tag ${ADV[r.advice] || 'a-hold'}">${esc(r.advice)}</span></td>
  </tr>`).join('');
}

document.querySelectorAll('#ind-filter button').forEach(b => {
  b.onclick = () => {
    document.querySelectorAll('#ind-filter button').forEach(x => x.classList.remove('on'));
    b.classList.add('on'); render(b.dataset.f);
  };
});
render('all');

// ---------------- 公开标的（宽基指数 + ETF） ----------------
const PUB = Array.isArray(D.assets) ? D.assets : [];
const QLABEL = { ok: '本次获取', stale: '日期滞后', cached: '本地缓存（本次未更新）',
                 missing: '无数据', invalid: '校验失败' };
const pubFmt = (v, p) => v == null ? '—' : Number(v).toLocaleString('zh-CN',
  { minimumFractionDigits: p, maximumFractionDigits: p });
const pubPct = v => v == null ? '—' : ((v > 0 ? '+' : '') + Number(v).toFixed(2) + '%');
const pubCls = v => v == null ? 'flat' : (v > 0.005 ? 'up' : (v < -0.005 ? 'down' : 'flat'));
function spark(history) {
  const pts = (history || []).filter(r => r && r.close != null).map(r => r.close);
  if (pts.length < 2) return '<span class="na">—</span>';
  const min = Math.min(...pts), max = Math.max(...pts), range = max - min;
  const coords = pts.map((v, i) => `${2 + i / (pts.length - 1) * 96},${range ? 29 - (v - min) / range * 26 : 16}`).join(' ');
  return `<svg class="spark" viewBox="0 0 100 32" role="img" aria-label="近60条趋势收盘"><polyline points="${coords}"/></svg>`;
}
function stateTag(a) {
  if (!a.state || a.state === 'UNKNOWN') return '<span class="na">—</span>';
  const cls = a.state === 'YES' ? 'ty' : (a.state === 'FLAT' ? 'tf' : 'tn');
  const col = a.state === 'YES' ? '#0b8043' : (a.state === 'FLAT' ? '#c9a227' : '#c9ccd1');
  const label = a.state === 'YES' ? '多头' : (a.state === 'FLAT' ? '持平' : '空头');
  const n = a.duration == null ? '' : ' ' + (a.left_censored ? '≥' : '') + a.duration + '天';
  const tip = a.transition_date ? `状态转换 ${a.transition_date}` : `观察起点 ${a.observed_since || '不足20条'}`;
  return `<span class="trend ${cls}" title="${esc(tip)}"><i style="background:${col}"></i>${label}${n}</span>`;
}
function renderPublic(filter) {
  const rows = PUB.filter(a => filter === 'all' || a.kind === filter);
  $('pub-count').textContent = `共 ${rows.length} 个`;
  $('pub-tb').innerHTML = rows.length ? rows.map(a => `<tr>
    <td><div class="sname">${esc(a.name)}</div><div class="rs">${esc(a.code)} · ${a.kind === 'etf' ? 'ETF' : '指数'}</div></td>
    <td><div class="date">${esc(a.date || '—')}</div>
      <span class="st ${a.quality === 'ok' ? '' : 'bad'}" title="${esc(a.error || '')}">${esc(a.quality_detail || QLABEL[a.quality] || '未知')}</span></td>
    <td class="num">${pubFmt(a.close, 3)}</td>
    <td class="num ${pubCls(a.pct_chg)}">${pubPct(a.pct_chg)}</td>
    <td>${stateTag(a)}</td>
    <td class="num">${pubFmt(a.ma20, 4)}</td>
    <td class="num ${pubCls(a.deviation)}">${pubPct(a.deviation)}</td>
    <td class="num">${a.duration == null ? '—' : (a.left_censored ? '≥' : '') + a.duration}</td>
    <td class="num"><b>${pubFmt(a.score, 1)}</b></td>
    <td class="num">${pubFmt(a.price_percentile, 1)} / ${pubFmt(a.amount_percentile, 1)}</td>
    <td>${spark(a.history)}</td>
  </tr>`).join('') : '<tr><td colspan="11" style="color:#c2c6cc;text-align:center;padding:30px">没有该类型的公开标的</td></tr>';
}
document.querySelectorAll('#pub-filter button').forEach(b => {
  b.onclick = () => {
    document.querySelectorAll('#pub-filter button').forEach(x => x.classList.remove('on'));
    b.classList.add('on'); renderPublic(b.dataset.pf);
  };
});
renderPublic('all');
if (D.public_meta) {
  $('pub-note').textContent = `旧版 21 个公开标的（9 个宽基指数 + 12 个 ETF）。规则分是旧版启发式，不是五维评级。`
    + ` 目标数据日 ${D.public_meta.target_date || '未知'}；本次获取 ${D.public_meta.ok}，滞后 ${D.public_meta.stale}，`
    + `缓存 ${D.public_meta.cached}，缺失 ${D.public_meta.missing}。没有行情的标的一律显示「无数据」，不用固定数字填充。`
    + ` 可计算规则分 ${D.public_meta.scored}/${D.public_meta.count}；指数源缺成交额时不计算规则分（显示「—」），不估算。`;
}

// ---------------- 本地持仓（仅 ETF，localStorage，不上传） ----------------
__PORTFOLIO_JS__
if (window.SectorPortfolio) window.SectorPortfolio.mount(D);
</script>
</body>
</html>
"""

if __name__ == "__main__":
    raise SystemExit(main())
