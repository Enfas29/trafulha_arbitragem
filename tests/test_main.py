import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main


class MarketsTests(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(main.classify("Bitcoin price tomorrow"), "cripto")
        self.assertEqual(main.classify("FOMC interest rate decision"), "economia")
        self.assertIsNone(main.classify("Torino vs Lazio"))
    def test_poly(self):
        def fake(url, params):
            return [{"title": "Crypto", "markets": [
                {"id": 1, "question": "Bitcoin above 100k", "active": True, "bestAsk": .42},
                {"id": 2, "question": "Tennis final", "active": True}]}]
        out = main.polylists(getter=fake)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["yes_ask"], .42)
        self.assertIsNone(out[0]["no_ask"])
    def test_kalshi(self):
        def fake(url, params):
            return {"markets": [
                {"ticker": "BTC", "title": "Bitcoin above 100k", "status": "open",
                 "yes_ask_dollars": "0.54", "no_ask_dollars": "0.49"}], "cursor": ""}
        out = main.kalshilists(getter=fake)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["yes_ask"], .54)
        self.assertEqual(out[0]["no_ask"], .49)
    def test_no_fake_arbitrage_on_title_match(self):
        con = main.db_open(":memory:")
        def poly():
            return [{"provider":"polymarket","market_id":"a","category":"cripto",
                     "title":"Bitcoin above 100k", "close_time":"",
                     "yes_ask": .45, "no_ask":None}]
        def kalshi():
            return [{"provider":"kalshi","market_id":"b","category":"cripto",
                     "title":"Bitcoin above 100k", "close_time":"",
                     "yes_ask": .47, "no_ask":.49}]
        out = main.scan(con, poly, kalshi, now=1800000000)
        self.assertEqual(out["text_matches_require_review"], 1)
        self.assertEqual(out["verified_arbitrages"], 0)
        self.assertEqual(out["virtual_trades"], 0)
        self.assertEqual(con.execute("select count(*) from markets").fetchone()[0], 2)
        con.close()
    def test_unavailable_source_does_not_invent_trades(self):
        con = main.db_open(":memory:")
        def bad():
            raise TimeoutError("synthetic")
        out = main.scan(con, bad, lambda: [], now=1800000000)
        self.assertEqual(out["errors"], {"polymarket":"TimeoutError"})
        self.assertEqual(out["virtual_trades"], 0)
        con.close()
    def test_forbidden_endpoint(self):
        with self.assertRaises(ValueError):
            main.public_get("https://example.com/orders", {})


if __name__ == "__main__":
    unittest.main()
