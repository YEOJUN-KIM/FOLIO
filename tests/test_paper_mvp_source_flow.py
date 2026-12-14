"""FOLIO-SCOUT-02: PAPER regressions through the guarded source (emergency stop, held-lot exit, holds). Synthetic data only.
Needs the isolated test database (same guard as test_paper_mvp.MvpBase); no network."""
import asyncio
import socket
import unittest
from unittest.mock import patch

from auto_trader import paper_mvp_source as pms
from tests.test_paper_mvp import MvpBase, run


class GuardedFlowBase(MvpBase):
    def setUp(self):
        super().setUp()
        real_connect = socket.socket.connect

        def only_isolated_loopback(sock, address, *a):       # the test DB / event-loop socketpair; never 5432, 8000 or outside
            host, port = (address[0], address[1]) if isinstance(address, tuple) else (None, None)
            if host not in ("127.0.0.1", "::1", "localhost") or port in (5432, 8000):
                raise AssertionError(f"unexpected network use: {host}:{port}")
            return real_connect(sock, address, *a)
        self.net = patch.object(socket.socket, "connect", only_isolated_loopback)
        self.net.start()
        self.guard = pms.GuardedSource(self.source)
        self.mvp.source = self.guard
        self.mvp.apply(self.balanced())
        self.engine.running = True

    def tearDown(self):
        self.net.stop()
        self.engine.running = False
        super().tearDown()

    def poll_until_held(self, limit=45):
        for _ in range(limit):
            self.poll()
            if self.broker.account().positions:
                return
        self.fail("no position was opened")

    def filled(self):
        return [(o.symbol, o.side.value) for o in reversed(self.broker.orders()) if o.status.value == "FILLED"]

    def codes(self):
        return [d.get("code") for d in self.mvp.status()["decisions"]]


class GuardedFlowTests(GuardedFlowBase):
    def test_guarded_source_buys_then_sells_the_held_lot(self):
        self.poll(60)
        self.assertEqual(self.filled(), [("100001", "BUY"), ("100001", "SELL")])
        self.assertEqual(self.broker.holding_quantity("100001"), 0)
        self.assertEqual(self.mvp.status()["data_source"], "SCOUT")
        self.assertFalse(self.mvp.status()["real_data_verified"])

    def test_entry_budget_exhausted_holds_new_entries(self):
        self.guard._entry = pms.CallBudget(0)
        self.poll(45)
        self.assertEqual(self.broker.orders(), [])
        self.assertIn("NO_DATA", self.codes())

    def test_held_lot_still_exits_when_entry_discovery_is_unavailable(self):
        self.poll_until_held()
        self.guard._entry = pms.CallBudget(0)                    # entry discovery refused from now on
        self.poll(30)
        self.assertEqual(self.filled(), [("100001", "BUY"), ("100001", "SELL")])
        self.assertEqual(self.broker.holding_quantity("100001"), 0)

    def test_total_source_outage_keeps_holding_and_places_no_order(self):
        self.poll_until_held()
        count = len(self.broker.orders())
        self.source.degrade = "unavailable"                      # no entry data, no prices
        self.poll(10)
        self.assertEqual(len(self.broker.orders()), count)
        self.assertTrue(self.broker.account().positions)         # never liquidated blindly

    def test_stale_and_no_clock_hold_with_the_guarded_source(self):
        for degrade, code in (("stale", "NO_DATA"), ("no_clock", "SCOUT_HOLD")):
            self.source.degrade = degrade
            self.poll(5)
            self.assertEqual(self.broker.orders(), [])
            self.assertIn(code, self.codes())


class GuardedEmergencyTests(GuardedFlowBase):
    def test_emergency_latch_blocks_auto_orders_and_keeps_held_lot(self):
        self.poll_until_held()
        self.broker.latch_emergency(self.clock())
        count = len(self.broker.orders())
        self.poll(40)                                            # the exit signal would fire in this window
        self.assertEqual(len(self.broker.orders()), count)
        self.assertTrue(self.broker.account().positions)
        self.assertTrue(self.broker.emergency_active())

    def test_real_loop_emergency_stop_then_no_orders(self):
        async def go():
            await self.mvp.start()
            await asyncio.sleep(0.3)
            await self.mvp.stop(emergency=True)
            n = len(self.broker.orders())
            self.clock.advance(minutes=30)
            await asyncio.sleep(2.2)
            return n
        n = run(go())
        self.assertEqual(len(self.broker.orders()), n)
        self.assertEqual(self.mvp.status()["run"]["state"], "emergency")


if __name__ == "__main__":
    unittest.main()
