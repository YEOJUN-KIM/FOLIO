"""FOLIO-BASELINE-03: stored-history reader over a SYNTHETIC query (no DB, no network)."""
import unittest
from datetime import datetime, timedelta
from decimal import Decimal

from auto_trader import paper_mvp_daily as daily
from auto_trader import paper_mvp_toss as toss
from auto_trader.paper_mvp_signals import BASELINE_V1 as P
from auto_trader.trading import KST

AS_OF = datetime(2026, 12, 11, 9, 10, tzinfo=KST)


def session_rows(day, symbol="005930", minutes=P.opening_range_minutes, volume=100):
    out = []
    for m in range(minutes):
        ev = datetime(day.year, day.month, day.day, 9, m, tzinfo=KST)
        out.append({"symbol": symbol, "event_at": ev, "available_at": ev + timedelta(minutes=1, seconds=2),
                    "collected_at": ev + timedelta(minutes=1, seconds=3), "volume": Decimal(volume)})
    return out


def days(n):
    d, out = AS_OF.date(), []
    while len(out) < n:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            out.append(d)
    return sorted(out)


class Reader(unittest.TestCase):
    def reader(self, rows):
        calls = []
        def query(sql, params):
            calls.append((sql, params))
            return list(rows)
        return toss.stored_history_reader(query), calls

    def test_full_history_available_and_single_bounded_read_only_select(self):
        rows = [r for d in days(P.rel_volume_days) for r in session_rows(d)]
        read, calls = self.reader(rows)
        out = daily.volume_history(read("005930", AS_OF), "005930", AS_OF)
        self.assertEqual(len(out), P.rel_volume_days)
        self.assertEqual(len(calls), 1)
        sql, params = calls[0]
        self.assertTrue(sql.lstrip().startswith("SELECT"))
        for word in ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER"):
            self.assertNotIn(word, sql.upper().replace("INTERVAL", ""))
        self.assertIn("available_at <=", sql)
        self.assertEqual(params[-1], toss.STORED_LOOKBACK_DAYS * P.opening_range_minutes + 1)

    def test_too_few_sessions_is_unavailable(self):
        read, _ = self.reader([r for d in days(P.rel_volume_days - 1) for r in session_rows(d)])
        self.assertIsNone(daily.volume_history(read("005930", AS_OF), "005930", AS_OF))

    def test_incomplete_session_and_conflicting_duplicate_are_unavailable(self):
        ds = days(P.rel_volume_days)
        rows = [r for d in ds for r in session_rows(d)]
        rows.append(dict(rows[0], volume=Decimal(999)))          # same minute, different volume
        read, _ = self.reader(rows)
        self.assertIsNone(daily.volume_history(read("005930", AS_OF), "005930", AS_OF))

    def test_identical_duplicate_is_collapsed(self):
        rows = [r for d in days(P.rel_volume_days) for r in session_rows(d)]
        read, _ = self.reader(rows + [dict(rows[0])])
        self.assertEqual(len(daily.volume_history(read("005930", AS_OF), "005930", AS_OF)), P.rel_volume_days)

    def test_future_available_and_today_rows_are_not_used(self):
        rows = [r for d in days(P.rel_volume_days) for r in session_rows(d)]
        rows += session_rows(AS_OF.date())                                     # today: never history
        rows[0] = dict(rows[0], available_at=AS_OF + timedelta(minutes=5))      # not yet available at as_of
        read, _ = self.reader(rows)
        self.assertIsNone(daily.volume_history(read("005930", AS_OF), "005930", AS_OF))

    def test_other_symbol_rows_ignored(self):
        rows = [r for d in days(P.rel_volume_days) for r in session_rows(d, symbol="000660")]
        read, _ = self.reader(rows)
        self.assertIsNone(daily.volume_history(read("005930", AS_OF), "005930", AS_OF))

    def test_truncation_and_bad_input_raise(self):
        limit = toss.STORED_LOOKBACK_DAYS * P.opening_range_minutes
        read, _ = self.reader([session_rows(days(1)[0])[0]] * (limit + 1))
        with self.assertRaises(ValueError):
            read("005930", AS_OF)
        with self.assertRaises(ValueError):
            read("../x", AS_OF)
        with self.assertRaises(ValueError):
            read("005930", datetime(2026, 12, 11, 9, 10))

    def test_default_has_no_history_reader(self):
        f = toss.toss_fetchers(object(), lambda: AS_OF)
        self.assertIsNone(f.history_rows)
        g = toss.toss_fetchers(object(), lambda: AS_OF, history_query=lambda s, p: [])
        self.assertTrue(callable(g.history_rows))


if __name__ == "__main__":
    unittest.main()
