# -*- coding: utf-8 -*-
"""V2 修复版回归测试（只测自己的 tests_v2，不依赖旧 tests）。"""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest

import pandas as pd

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import build          # noqa: E402
import core_public    # noqa: E402
import fetch          # noqa: E402
import market_calendar as cal  # noqa: E402

SH = dt.timezone(dt.timedelta(hours=8))


def make_bars(n=220, start=dt.date(2026, 1, 5), drift=0.4, vol=1.0, seed=1):
    """构造可控日线：工作日序列 + 稳步上行 + 温和放量。"""
    import random
    rnd = random.Random(seed)
    rows, d, px = [], start, 1000.0
    for _ in range(n):
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        px *= (1 + (drift + rnd.uniform(-vol, vol)) / 100)
        amt = 5e9 * (1 + 0.5 * (0.01 * len(rows)) + rnd.uniform(-0.1, 0.1))
        rows.append({"日期": d.strftime("%Y-%m-%d"), "开盘价": px * 0.995,
                     "最高价": px * 1.01, "最低价": px * 0.99, "收盘价": px,
                     "成交量": amt / px, "成交额": amt})
        d += dt.timedelta(days=1)
    return pd.DataFrame(rows)


class TestCalendar(unittest.TestCase):
    def test_weekend_uses_friday(self):
        e = cal.expected_data_date(dt.datetime(2026, 12, 5, 10, 0, tzinfo=SH))
        self.assertEqual(str(e["expected"]), "2026-12-04")

    def test_intraday_uses_previous_day(self):
        e = cal.expected_data_date(dt.datetime(2026, 12, 4, 10, 0, tzinfo=SH))
        self.assertEqual(str(e["expected"]), "2026-12-03")
        self.assertTrue(e["intraday"])

    def test_after_settle_uses_today(self):
        e = cal.expected_data_date(dt.datetime(2026, 12, 4, 16, 0, tzinfo=SH))
        self.assertEqual(str(e["expected"]), "2026-12-04")
        self.assertFalse(e["intraday"])

    def test_holiday_is_not_trading_day(self):
        self.assertFalse(cal.is_trading_day(dt.date(2026, 10, 1)))
        e = cal.expected_data_date(dt.datetime(2026, 10, 1, 16, 0, tzinfo=SH))
        self.assertEqual(str(e["expected"]), "2026-09-30")

    def test_calendar_marks_unverified_range(self):
        info = cal.calendar_info(dt.date(2031, 3, 3))
        self.assertFalse(info["verified"])


class TestMath(unittest.TestCase):
    def test_pct_rank(self):
        s = pd.Series([1, 2, 3, 4])
        self.assertAlmostEqual(build.pct_rank(s, 3), 75.0)
        self.assertIsNone(build.pct_rank(pd.Series([], dtype=float), 1))

    def test_median_even_uses_mean_of_middle(self):
        self.assertEqual(build.median([1, 2, 3, 4]), 2.5)
        self.assertEqual(build.median([1, 2, 3]), 2)

    def test_flat_band_definition(self):
        self.assertEqual(build.trend_state(100.05, 100.0), "持平")
        self.assertEqual(build.trend_state(101.0, 100.0), "多头")
        self.assertEqual(build.trend_state(99.0, 100.0), "空头")

    def test_atr_formula_and_sample(self):
        df = make_bars(220)
        info = build.analyze(df)
        d = info["details"]
        # 手工核对最后一根：TR = max(H-L, |H-prevC|, |L-prevC|)
        close = pd.to_numeric(df["收盘价"])
        high = pd.to_numeric(df["最高价"])
        low = pd.to_numeric(df["最低价"])
        prev = close.shift(1)
        tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
        atr = tr.rolling(20).mean().iloc[-1]
        expect = round(float(atr / close.iloc[-1] * 100), 2)
        self.assertAlmostEqual(d["atr_pct"], expect, places=2)
        self.assertEqual(d["atr_sample"], 220 - 19)   # rolling(20) 从第 20 根起算
        self.assertIsNotNone(info["dims"]["volatility"])

    def test_trend_days_excludes_warmup_and_marks_lower_bound(self):
        df = make_bars(220, drift=1.0, vol=0.2)
        info = build.analyze(df)
        self.assertEqual(info["details"]["trend_state"], "多头")
        self.assertLessEqual(info["details"]["trend_days"], info["bars"] - 19)
        self.assertTrue(info["details"]["trend_lower_bound"])  # 全程在 MA20 上方


class TestLabels(unittest.TestCase):
    def test_shrink_plus_crash_is_not_bottom_signal(self):
        label, score = build.volume_label(20, 20, 15, -4.0, -9.0, 0.4)
        self.assertEqual(label, "缩量阴跌")
        self.assertLess(score, 12)

    def test_shrink_at_low_is_pending_not_confirmed(self):
        label, score = build.volume_label(20, 20, 20, -0.5, -2.0, 0.5)
        self.assertEqual(label, "低位缩量待确认")
        self.assertNotIn("止跌", label)

    def test_high_volume_dump(self):
        self.assertEqual(build.volume_label(95, 96, 80, -3.0, 0.0, 2.0)[0], "放量杀跌")


class TestAtomicWrite(unittest.TestCase):
    def test_failed_write_keeps_old_file(self):
        tmpdir = tempfile.mkdtemp()
        try:
            path = os.path.join(tmpdir, "x.csv")
            pd.DataFrame({"a": [1]}).to_csv(path, index=False)
            before = open(path, encoding="utf-8").read()
            with self.assertRaises(Exception):
                fetch._atomic_write_csv(object(), path)   # 没有 to_csv -> 抛错
            self.assertEqual(open(path, encoding="utf-8").read(), before)
            self.assertFalse(os.path.exists(path + ".tmp"))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestBuildEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.data)
        self._old = (build.DATA, build.OUT, build.HEALTH)
        build.DATA = self.data
        build.OUT = os.path.join(self.tmp, "index.html")
        build.HEALTH = os.path.join(self.tmp, "health.json")

    def tearDown(self):
        build.DATA, build.OUT, build.HEALTH = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, names, flow=True, summary=True, flow_date=None,
               summary_date=None, universe_extra=()):
        frames = {}
        for i, n in enumerate(names):
            frames[n] = make_bars(220, seed=i)
            frames[n].to_csv(os.path.join(self.data, f"{n}.csv"), index=False)
        ds = str(frames[names[0]]["日期"].iloc[-1])
        flow_date = flow_date or ds
        summary_date = summary_date or ds
        if summary:
            rows = [{"日期": summary_date, "板块": n, "涨跌幅": 1.0, "成交额": 100.0,
                     "上涨家数": 30, "下跌家数": 10} for n in names]
            pd.DataFrame(rows).to_csv(os.path.join(self.data, "_summary.csv"), index=False)
        if flow:
            rows = [{"板块": n, "net1": 5.0, "net3": 6.0, "net5": 8.0, "net10": 9.0,
                     "日期": flow_date, "取数时间": "2026-12-04 15:41:00",
                     "日期依据": "交易日历推定", "单位": "亿元"} for n in names]
            pd.DataFrame(rows).to_csv(os.path.join(self.data, "_flow.csv"), index=False)
        if universe_extra:
            with open(os.path.join(self.data, "_universe.json"), "w", encoding="utf-8") as f:
                json.dump({"names": list(names) + list(universe_extra)}, f, ensure_ascii=False)
        return ds

    def _payload(self):
        html = open(build.OUT, encoding="utf-8").read()
        raw = html.split("const D = ", 1)[1].split(";\n", 1)[0]
        return html, json.loads(raw)

    def test_full_data_scores_and_escapes(self):
        names = ["银行", "游戏"]
        self._write(names, universe_extra=["<script>alert(1)</script>"])
        self.assertEqual(build.main(), 0)
        html, p = self._payload()
        self.assertNotIn("NaN", html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertEqual(len(p["rows"]), 3)          # 缺失标的仍保留在池统计
        scored = [r for r in p["rows"] if r["score"] is not None]
        self.assertEqual(len(scored), 2)
        self.assertTrue(all(r["parts"]["flow"] is not None for r in scored))
        missing = [r for r in p["rows"] if r["score"] is None][0]
        self.assertEqual(missing["advice"], "数据不足")

    def test_missing_flow_gives_no_score(self):
        self._write(["银行"], flow=False)
        build.main()
        _, p = self._payload()
        r = p["rows"][0]
        self.assertIsNone(r["score"])
        self.assertEqual(r["advice"], "数据不足")
        self.assertIsNone(r["parts"]["flow"])
        self.assertIn("资金", "".join(r["missing"]))

    def test_stale_flow_date_rejected(self):
        self._write(["银行"], flow_date="2026-12-01")
        build.main()
        _, p = self._payload()
        r = p["rows"][0]
        self.assertIsNone(r["score"])
        self.assertIsNone(r["net5"])

    def test_flow_without_date_is_unverified(self):
        self._write(["银行"], flow=False)
        pd.DataFrame([{"板块": "银行", "net1": 1, "net3": 1, "net5": 1, "net10": 1}]).to_csv(
            os.path.join(self.data, "_flow.csv"), index=False)
        build.main()
        _, p = self._payload()
        self.assertIsNone(p["rows"][0]["score"])
        self.assertIn("未认证", json.dumps(p["rows"][0]["missing"], ensure_ascii=False))

    def test_stale_summary_rejected(self):
        self._write(["银行"], summary_date="2026-12-01")
        build.main()
        _, p = self._payload()
        r = p["rows"][0]
        self.assertIsNone(r["breadth"])
        self.assertIsNone(r["score"])

    def test_incomplete_flag_in_health(self):
        self._write(["银行"], flow=False)
        build.main()
        h = json.load(open(build.HEALTH, encoding="utf-8"))
        self.assertFalse(h["ok"])
        self.assertEqual(h["integrity"], "incomplete")


class TestStatusGating(unittest.TestCase):
    def test_risk_label_overrides_bullish(self):
        """风险标签必须优先于「多头就一直持有」。"""
        rows_src = open(os.path.join(BASE, "build.py"), encoding="utf-8").read()
        self.assertIn('elif label in RISK_LABELS:\n            base["advice"] = "回避"', rows_src)


def make_public_bars(n=220, start=dt.date(2026, 1, 5), drift=0.3, vol=0.8, seed=3,
                     with_amount=True):
    """公开标的日线（中文列，含趋势收盘）。"""
    import random
    rnd = random.Random(seed)
    rows, d, px = [], start, 3.0
    for _ in range(n):
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        px *= (1 + (drift + rnd.uniform(-vol, vol)) / 100)
        amt = 1e8 * (1 + rnd.uniform(-0.2, 0.2))
        row = {"日期": d.strftime("%Y-%m-%d"), "开盘价": px * 0.995, "最高价": px * 1.01,
               "最低价": px * 0.99, "收盘价": round(px, 4), "成交量": amt / px,
               "趋势收盘": round(px, 4)}
        if with_amount:
            row["成交额"] = amt
        rows.append(row)
        d += dt.timedelta(days=1)
    return pd.DataFrame(rows)


class TestPublicAssets(unittest.TestCase):
    def test_assets_config_is_21_and_public_only(self):
        assets = core_public.load_assets(os.path.join(BASE, "assets.json"))
        self.assertEqual(len(assets), 21)
        self.assertEqual(sum(a["kind"] == "index" for a in assets), 9)
        self.assertEqual(sum(a["kind"] == "etf" for a in assets), 12)
        self.assertTrue(all(set(a) == {"kind", "code", "name"} for a in assets))

    def test_normalize_rejects_bad_price(self):
        with self.assertRaises(ValueError):
            core_public.normalize([{"日期": "2026-01-05", "收盘价": "abc"}])
        with self.assertRaises(ValueError):
            core_public.normalize([{"日期": "2026-01-05", "收盘价": -1}])
        rows = core_public.normalize([{"日期": "2026-01-05", "收盘价": 3.5,
                                       "成交额": None, "趋势收盘": None}])
        self.assertEqual(rows[0]["trend_close"], 3.5)
        self.assertIsNone(rows[0]["amount"])

    def test_percentile_needs_30_samples_and_is_strict(self):
        self.assertEqual(core_public.percentile(list(range(10)), 5), (None, 10))
        pct, n = core_public.percentile(list(range(40)), 20)
        self.assertEqual(n, 40)
        self.assertAlmostEqual(pct, 50.0)

    def test_analyze_state_and_no_fake_amount_score(self):
        rows = core_public.normalize(make_public_bars(220, drift=1.0, vol=0.1,
                                                      with_amount=False).to_dict("records"))
        m = core_public.analyze(rows)
        self.assertEqual(m["state"], "YES")
        self.assertIsNone(m["amount_percentile"])
        self.assertIsNone(m["score"])            # 成交额缺失 -> 不评分
        self.assertIsNone(m["score_parts"])
        self.assertEqual(len(m["history"]), 60)
        self.assertTrue(m["left_censored"])

    def test_missing_asset_is_marked_not_filled(self):
        tmp = tempfile.mkdtemp()
        try:
            pub = os.path.join(tmp, "public")
            os.makedirs(pub)
            make_public_bars(60).to_csv(os.path.join(pub, "etf_588000.csv"), index=False)
            assets = os.path.join(tmp, "assets.json")
            with open(assets, "w", encoding="utf-8") as f:
                json.dump([{"kind": "etf", "code": "588000", "name": "科创50ETF"},
                           {"kind": "index", "code": "000300", "name": "沪深300"}], f,
                          ensure_ascii=False)
            rows, meta = build.load_public_assets(dt.date(2026, 12, 4), assets, pub,
                                                  os.path.join(tmp, "no_status.json"))
            self.assertEqual(meta["count"], 2)
            self.assertEqual(meta["missing"], 1)
            missing = [r for r in rows if r["code"] == "000300"][0]
            self.assertIsNone(missing["close"])
            self.assertEqual(missing["quality"], "missing")
            self.assertEqual(missing["state"], "UNKNOWN")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestMergedOutput(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.data)
        self._old = (build.DATA, build.OUT, build.HEALTH)
        build.DATA = self.data
        build.OUT = os.path.join(self.tmp, "index.html")
        build.HEALTH = os.path.join(self.tmp, "health.json")
        make_bars(220).to_csv(os.path.join(self.data, "银行.csv"), index=False)
        pd.DataFrame([{"板块": "银行", "net1": 1, "net3": 1, "net5": 2, "net10": 2,
                       "日期": "2026-12-04", "取数时间": "2026-12-04 15:41:00",
                       "日期依据": "交易日历推定"}]).to_csv(
            os.path.join(self.data, "_flow.csv"), index=False)
        pd.DataFrame([{"日期": "2026-12-04", "板块": "银行", "涨跌幅": 1.0,
                       "成交额": 100.0, "上涨家数": 30, "下跌家数": 10}]).to_csv(
            os.path.join(self.data, "_summary.csv"), index=False)

    def tearDown(self):
        build.DATA, build.OUT, build.HEALTH = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_title_public_section_and_portfolio_payload(self):
        build.main()
        html = open(build.OUT, encoding="utf-8").read()
        self.assertIn("<title>板块量价雷达 V2</title>", html)
        self.assertIn("公开标的 · 宽基指数与 ETF", html)
        self.assertIn("我的本地持仓（仅 ETF）", html)
        self.assertIn("SectorPortfolio", html)
        raw = html.split("const D = ", 1)[1].split(";\n", 1)[0]
        p = json.loads(raw)
        self.assertEqual(len(p["assets"]), 21)
        self.assertTrue(p["portfolio_local"])
        self.assertEqual(sum(a["kind"] == "index" for a in p["assets"]), 9)
        self.assertTrue(all(a["quality"] == "missing" for a in p["assets"]))
        self.assertNotIn("NaN", html)

    def test_health_contract_keys(self):
        build.main()
        h = json.load(open(build.HEALTH, encoding="utf-8"))
        self.assertTrue(h["v2"])
        self.assertEqual(h["industry_count"], 1)
        self.assertEqual(h["public_asset_count"], 21)
        self.assertTrue(h["portfolio_local"])
        self.assertEqual(h["version"], "v2-merged")


if __name__ == "__main__":
    unittest.main(verbosity=2)
