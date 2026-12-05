"""Synthetic fixtures are ONLY tests, never website market data."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from core import CN, ROOT, analyze, finite, load_assets, normalize, percentile, write_json
from build import make_payload, build
from fetch import closed_date, expected_session, collect, load_cache


def bars(n=70, descending=False):
    return [{"date": (datetime(2025, 1, 1) + timedelta(days=i)).strftime("%Y-%m-%d"),
             "close": 100 + (-i if descending else i), "amount": 1000 + i, "pct_chg": 1.5} for i in range(n)]


class CoreTests(unittest.TestCase):
    def test_column_name_mapping(self):
        result = normalize([{"日期":"2025-01-01", "收盘":"1.2", "成交额":"100", "多余列":999}])
        self.assertEqual(result[0]["close"], 1.2)
        self.assertEqual(result[0]["amount"], 100)

    def test_unsorted_duplicate_dates(self):
        self.assertEqual([x["close"] for x in normalize([{"date":"2025-01-02","close":2}, {"date":"2025-01-01","close":1}, {"date":"2025-01-02","close":3}])], [1,3])

    def test_nan_invalid_prices(self):
        for value in [float('nan'), 0, -1, None, True, float('inf')]:
            with self.assertRaises(ValueError): normalize([{"date":"2025-01-01","close":value}])

    def test_missing_columns(self):
        with self.assertRaises(ValueError): normalize([{"date":"2025-01-01","price":2}])

    def test_drop_intraday(self):
        self.assertEqual(len(normalize(bars(2), '2025-01-01')), 1)

    def test_empty_rejected(self):
        with self.assertRaises(ValueError): normalize([])

    def test_ma_warmup_unknown(self):
        x = analyze(bars(19), bars(19), 'test')
        self.assertEqual(x['state'], 'UNKNOWN')
        self.assertIsNone(x['duration'])

    def test_rising_state_duration_and_censoring(self):
        x = analyze(bars(40), bars(40), 'test')
        self.assertEqual(x['state'], 'YES')
        self.assertEqual(x['duration'], 21)
        self.assertTrue(x['left_censored'])
        self.assertIsNone(x['transition_date'])

    def test_equality_flat(self):
        r = bars(40)
        for row in r: row['close'] = 2
        self.assertEqual(analyze(r, r, 'test')['state'], 'FLAT')

    def test_real_transition(self):
        r = bars(40); r[-1]['close'] = 50
        x = analyze(r, r, 'test')
        self.assertEqual(x['state'], 'NO')
        self.assertEqual(x['duration'], 1)
        self.assertEqual(x['transition_date'], r[-1]['date'])
        self.assertFalse(x['left_censored'])

    def test_next_threshold_is_last19(self):
        r = bars(40); x = analyze(r,r,'test')
        self.assertEqual(x['next_threshold'], sum(t['close'] for t in r[-19:])/19)
        self.assertNotEqual(x['ma20'], x['next_threshold'])

    def test_raw_and_adjusted_separate(self):
        raw=bars(40); adjusted=[{**r,'close':r['close']/2} for r in raw]
        x=analyze(raw,adjusted,'前复权日线')
        self.assertEqual(x['close'],139)
        self.assertEqual(x['trend_close'],69.5)

    def test_mismatch_rejected(self):
        with self.assertRaises(ValueError): analyze(bars(40), bars(39), 'test')

    def test_percentile_has_no_fake_neutral(self):
        self.assertEqual(percentile([1]*29,1),(None,29))
        self.assertEqual(percentile([1]*30,1),(0.0,30))
        self.assertEqual(percentile(range(300), 100)[1],250)

    def test_missing_volume_no_score(self):
        r=bars(40)
        for row in r: row['amount']=None
        self.assertIsNone(analyze(r,r,'test')['score'])

    def test_score_boundaries(self):
        for r in (bars(70),bars(70,True)):
            score=analyze(r,r,'test')['score']
            self.assertGreaterEqual(score,0)
            self.assertLessEqual(score,100)

    def test_daily_cutoff_and_weekend(self):
        now=datetime(2026,12,5,10,tzinfo=CN)
        self.assertEqual(expected_session(now,[]),('2026-12-04','工作日估计（节假日未核实）'))
        self.assertEqual(closed_date(datetime(2026,12,4,14,tzinfo=CN)).isoformat(),'2026-12-03')

    def test_calendar_holiday(self):
        now=datetime(2026,10,1,17,tzinfo=CN)
        self.assertEqual(expected_session(now,['2026-09-30','2026-10-09'])[0],'2026-09-30')

    def test_config_no_portfolio_fields(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'config.json'; write_json(p,[{'kind':'etf','code':'588000','name':'X','cost':1}])
            with self.assertRaises(ValueError): load_assets(p)

    def test_serialize_nan_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError): write_json(Path(d)/'bad.json',{'value':float('nan')})

    def test_no_data_honest_payload(self):
        with tempfile.TemporaryDirectory() as d:
            p=make_payload(load_assets(),d)
            self.assertEqual(len(p['assets']),21)
            self.assertTrue(all(a['quality']=='missing' and 'close' not in a for a in p['assets']))

    def test_failure_keeps_cache_and_status(self):
        asset={'kind':'etf','code':'588000','name':'Test'}
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)
            write_json(path/'cache.json',{'schema':1,'entries':{'etf:588000':{'raw':bars(40),'trend':bars(40),'basis':'test'}}})
            with patch('fetch.bounded_call',return_value={'error':'ValueError'}):
                report=collect([asset],path)
            self.assertEqual(report['fresh_count'],0)
            self.assertEqual(report['items']['etf:588000']['status'],'cached')
            self.assertEqual(len(load_cache(path/'cache.json')['entries']['etf:588000']['raw']),40)
            p=make_payload([asset],path)
            self.assertEqual(p['assets'][0]['quality'],'cached')

    def test_rate_limit_circuit_stops_other_quotes(self):
        assets=[{'kind':'etf','code':'588000','name':'A'}, {'kind':'index','code':'000300','name':'B'}]
        with tempfile.TemporaryDirectory() as d:
            with patch('fetch.bounded_call',side_effect=[{'dates':[]},{'error':'Push2RateLimitError'}]) as calls:
                report=collect(assets,d)
            self.assertEqual(calls.call_count,2)
            self.assertEqual(report['items']['index:000300']['error'],'RateLimitCircuitOpen')

    def test_interrupted_fetch_invalidates_old_success(self):
        asset={'kind':'etf','code':'588000','name':'Test'}
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)
            write_json(path/'status.json',{'fresh_count':1,'requested_count':1})
            with patch('fetch.bounded_call',side_effect=[{'dates':[]},RuntimeError('interrupted')]):
                with self.assertRaises(RuntimeError): collect([asset],path)
            report=json.loads((path/'status.json').read_text(encoding='utf-8'))
            self.assertEqual(report['fresh_count'],0)
            self.assertEqual(report['items']['etf:588000']['error'],'NotCompleted')

    def test_reject_unknown_files_in_publish_dir(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)
            (path/'portfolio.json').write_text('{}')
            with self.assertRaises(ValueError): build(path,path)
            self.assertTrue((path/'portfolio.json').exists())

    def test_provider_date_regression_keeps_previous_data(self):
        asset={'kind':'etf','code':'588000','name':'Test'}
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)
            write_json(path/'cache.json',{'schema':1,'entries':{'etf:588000':{'raw':bars(40),'trend':bars(40),'basis':'test'}}})
            with patch('fetch.bounded_call',side_effect=[{'dates':[]},{'raw':bars(30),'trend':bars(30),'basis':'test'}]):
                report=collect([asset],path)
            self.assertEqual(report['items']['etf:588000']['error'],'DateRegression')
            self.assertEqual(len(load_cache(path/'cache.json')['entries']['etf:588000']['raw']),40)

    def test_build_publish_allowlist_and_no_private(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d); (path/'portfolio.json').write_text('{"private_cost":12345}')
            with patch('build.write_json'):
                build(path/'site',path)
            names={p.name for p in (path/'site').iterdir()}
            self.assertEqual(names,{'index.html','app.js','styles.css','market-data.js','.nojekyll'})
            self.assertNotIn('private_cost',(path/'site/market-data.js').read_text(encoding='utf-8'))


if __name__ == '__main__': unittest.main()
