"""V17: repeated opportunities per fixture; all tests are offline virtual money."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import paper_v12 as paper
import monitor_v11 as monitor
from test_market_contracts_v16 import build_soccer_fixture, build_hockey_fixture
from test_paper_contracts_v16 import alternative_proposition
from test_paper_live_v13 import LiveLedgerTests
from market_costs_v15 import FeeContext


class RepeatFixtureTests(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        self.conn = paper.open_database(":memory:")
        self.addCleanup(self.conn.close)
        self.pair = build_soccer_fixture(self.now)[0]

    def quote(self, pair, payout=100):
        now = time.time()
        fee = FeeContext(str(pair["poly"]["id"]), .03, 1, .01, now, now + 800)
        q = paper.quote_for_payout([(.4, 1000)], [(.5, 1000)],
                                   payout, 1, fee_context=fee)
        self.assertIsNotNone(q)
        return q

    def book(self, pair=None, odds=(2.5, 2.0), payout=100):
        pair = pair or self.pair
        return paper.book_shadow_trade(
            self.conn, pair, self.quote(pair, payout),
            "PRE_JOGO", opening_odds=odds)

    def test_not_repeated_within_cooldown_or_without_new_prices(self):
        first = self.book()
        self.assertIsNotNone(first)
        initial = paper.free_balances(self.conn)
        self.assertIsNone(self.book(odds=(2.4, 2.0)))
        self.assertEqual(paper.free_balances(self.conn), initial)
        with patch.object(paper.time, "time", return_value=self.now + 91):
            self.assertIsNone(self.book())
        self.assertEqual(paper.free_balances(self.conn), initial)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM paper_v12_trades").fetchone()[0], 1)

    def test_changed_price_reopens_same_pair_after_cooldown(self):
        first = self.book()
        self.assertIsNotNone(first)
        with patch.object(paper.time, "time", return_value=self.now + 91):
            second = self.book(odds=(2.25, 2.0))
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(DISTINCT event_key) FROM paper_v12_trades").fetchone()[0], 2)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(DISTINCT fixture_key) FROM paper_v12_trades").fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM paper_v12_open_notifications").fetchone()[0], 2)
        message = paper.format_open_message(self.conn, second)
        self.assertIn("2.ª entrada neste jogo", message)

    def test_different_proposition_after_cooldown_and_three_entry_cap(self):
        self.assertIsNotNone(self.book())
        changed = alternative_proposition(self.now)
        with patch.object(paper.time, "time", return_value=self.now + 91):
            self.assertIsNotNone(self.book(changed))
        with patch.object(paper.time, "time", return_value=self.now + 182):
            self.assertIsNotNone(self.book(odds=(2.25, 2.0)))
        balances = paper.free_balances(self.conn)
        with patch.object(paper.time, "time", return_value=self.now + 273):
            self.assertIsNone(self.book(changed, odds=(2.1, 2.0)))
        self.assertEqual(paper.free_balances(self.conn), balances)
        self.assertEqual(paper.fixture_entry_block_reason(
            self.conn, paper.fixture_key_for_pair(self.pair), self.now + 273),
            "limite_operacoes_jogo")

    def test_fixture_exposure_bounded_even_if_other_wallets_have_cash(self):
        key = paper.fixture_key_for_pair(self.pair)
        self.assertEqual(paper.allocation_budget(self.conn, key).total_cap_cents, 40000)
        q = paper.select_shadow_quote([(.4, 1000)], [(.5, 1000)], 1,
                                      100000, 100000,
                                      allocation=paper.allocation_budget(self.conn, key))
        self.assertIsNotNone(q)
        first = paper.try_paper_entry(
            self.conn, self.pair, [(.4, 1000)], [(.5, 1000)], 1,
            "PRE_JOGO", .01)
        self.assertIsNotNone(first)
        self.assertLessEqual(paper.allocation_budget(
            self.conn, key).total_cap_cents, 20000)
        self.assertEqual(paper.allocation_budget(
            self.conn, key).total_cap_cents,
            max(0, 60000 - first[1].total_cents))
        self.assertGreaterEqual(paper.allocation_budget(self.conn).total_cap_cents,
                                paper.allocation_budget(self.conn, key).total_cap_cents)

    def test_monitor_reports_cooldown_before_reading_prices(self):
        first = self.book()
        self.assertIsNotNone(first)
        audit = {}
        opened, reason = monitor.attempt_paper_entry(
            self.pair, [(.4, 1000)], [(.5, 1000)],
            time.monotonic(), time.monotonic(), 1, self.conn, "PRE_JOGO",
            fee_context=self.quote(self.pair).fee_context, audit=audit)
        self.assertIsNone(opened)
        self.assertEqual(reason, "intervalo_minimo_jogo")
        self.assertEqual(audit.get("reason"), reason)

    def test_old_sports_without_sx_identifier_keep_original_pair_dedup(self):
        self.assertIsNone(paper.fixture_key_for_pair({
            "sx": {"sport": "basketball", "start": self.now,
                   "teams": ("Example A", "Example B")}}))
        self.assertIsNotNone(paper.fixture_key_for_pair({
            "sx": {"sport": "basketball", "start": self.now,
                   "event_id": "game-123", "teams": ("Example A", "Example B")}}))

    def test_simultaneous_distinct_fixture_entries_do_not_bypass_cooldown(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "money.sqlite3"
            paper.open_database(path).close()
            first, second = self.pair, alternative_proposition(self.now)
            barrier = threading.Barrier(2)
            def submit(pair):
                db = paper.open_database(path)
                try:
                    barrier.wait(timeout=10)
                    now = time.time()
                    fee = FeeContext(str(pair["poly"]["id"]), .03, 1, .01, now, now + 900)
                    quote = paper.quote_for_payout([(.4, 1000)], [(.5, 1000)], 100, 1,
                                                   fee_context=fee)
                    return paper.book_shadow_trade(
                        db, pair, quote, "PRE_JOGO", opening_odds=(2.5, 2.0))
                finally:
                    db.close()
            with ThreadPoolExecutor(max_workers=2) as pool:
                ids = list(pool.map(submit, (first, second)))
            self.assertEqual(sum(v is not None for v in ids), 1)
            db = paper.open_database(path)
            try:
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM paper_v12_trades").fetchone()[0], 1)
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM paper_v12_open_notifications").fetchone()[0], 1)
            finally:
                db.close()

    def test_database_migration_retains_wallets_and_old_fixture(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "old.sqlite3"
            db = paper.open_database(path)
            try:
                trade = paper.book_shadow_trade(
                    db, self.pair, self.quote(self.pair), "PRE_JOGO",
                    opening_odds=(2.5, 2))
                self.assertIsNotNone(trade)
                before = paper.free_balances(db)
                db.execute("DROP INDEX paper_v18_fixture_lookup")
                db.execute("DROP INDEX paper_v18_signal_unique")
                for col in ("entry_signal_key", "entry_poly_price", "entry_sx_price"):
                    db.execute(f"ALTER TABLE paper_v12_trades DROP COLUMN {col}")
                db.execute("CREATE UNIQUE INDEX paper_v16_fixture_once "
                           "ON paper_v12_trades(fixture_key) "
                           "WHERE fixture_key IS NOT NULL AND status<>'RESET_ARCHIVED'")
                db.execute("DELETE FROM paper_v13_migrations WHERE version=18")
                db.commit()
            finally:
                db.close()
            db = paper.open_database(path)
            try:
                self.assertEqual(paper.free_balances(db), before)
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM paper_v12_trades").fetchone()[0], 1)
                self.assertEqual(db.execute(
                    "PRAGMA quick_check").fetchone()[0], "ok")
                self.assertEqual(db.execute(
                    "SELECT MAX(version) FROM paper_v13_migrations").fetchone()[0], 18)
                self.assertNotIn("paper_v16_fixture_once", {
                    row[1] for row in db.execute("PRAGMA index_list(paper_v12_trades)")})
                backup = db.execute(
                    "SELECT backup_path FROM paper_v13_migrations WHERE version=18"
                ).fetchone()[0]
                self.assertTrue(Path(backup).is_file())
            finally:
                db.close()


class RepeatLiveTests(unittest.TestCase):
    def setUp(self):
        self.live = LiveLedgerTests("test_valid_live_entry_persists_proof_and_friendly_notice_atomically")
        self.live.setUp()
        self.addCleanup(self.live.doCleanups)

    def test_score_change_allows_second_live_opportunity(self):
        case = self.live
        case.evidence["score"] = "2-0"
        first = case.enter()
        self.assertIsNotNone(first)
        for key in ("candidate_started_mono", "delay_started_mono", "delay_ready_mono",
                    "checks_started_mono", "checked_mono", "valid_until_mono"):
            case.evidence[key] += 91
        case.evidence["checked_epoch"] += 91
        case.evidence["score"] = "2-1"
        case.mono += 91
        case.epoch += 91
        second = case.enter(deadline=193.0)
        self.assertIsNotNone(second)
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(case.conn.execute(
            "SELECT COUNT(*) FROM paper_v12_trades").fetchone()[0], 2)
        self.assertEqual(case.conn.execute(
            "SELECT COUNT(*) FROM paper_v12_open_notifications").fetchone()[0], 2)

    def test_identical_score_and_price_after_cooldown_is_rejected(self):
        case = self.live
        case.evidence["score"] = "2-0"
        self.assertIsNotNone(case.enter())
        for key in ("candidate_started_mono", "delay_started_mono", "delay_ready_mono",
                    "checks_started_mono", "checked_mono", "valid_until_mono"):
            case.evidence[key] += 91
        case.evidence["checked_epoch"] += 91
        case.mono += 91
        case.epoch += 91
        before = paper.free_balances(case.conn)
        self.assertIsNone(case.enter(deadline=193.0))
        self.assertEqual(paper.free_balances(case.conn), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
