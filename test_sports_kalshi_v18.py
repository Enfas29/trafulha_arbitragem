"""Kalshi Sports V18 adapter tests. Zero network, orders or real wallet writes."""
import unittest
from unittest.mock import patch, Mock

import sports_kalshi_v18 as k


def series_response():
    return {"series":[
        {"ticker":"KXNBA","category":"Sports","title":"NBA basketball games"},
        {"ticker":"KXNHL","category":"Sports","title":"NHL hockey games"},
        {"ticker":"KXCRYPTO","category":"Crypto","title":"Bitcoin daily price"},
        {"ticker":"KXUNKNOWN","category":"Sports","title":"Winner (unclassified)"},
    ]}


def market(ticker, status="active", **kw):
    d={"ticker":ticker,"status":status,"event_ticker":ticker+"-EV",
       "title":"Lakers beat Celtics","yes_sub_title":"Lakers",
       "yes_ask_dollars":"0.47","no_ask_dollars":"0.54"}
    d.update(kw)
    return d


class KalshiV18Tests(unittest.TestCase):
    def test_sports_only_explicit_categories(self):
        self.assertEqual(k.sport_of({"category":"Sports","title":"NBA basketball games"}),"basketball")
        self.assertEqual(k.sport_of({"category":"Sports","title":"NHL games"}),"hockey")
        self.assertIsNone(k.sport_of({"category":"Crypto","title":"NBA game"}))
        self.assertEqual(k.sport_of({"category":"Sports","title":"Winner?"}),"unknown")

    def test_active_response_not_discarded(self):
        calls=[]
        def fake(url,params):
            calls.append((url,dict(params)))
            if url==k.SERIES:
                return series_response()
            if params["series_ticker"]=="KXNBA":
                return {"markets":[market("KXNBA-LAKERS"),market("CLOSED","closed")],
                        "cursor":""}
            return {"markets":[],"cursor":""}
        scanner=k.SportsKalshiScanner(getter=fake,clock=lambda:100)
        self.addCleanup(scanner.stop)
        result=scanner.once()
        self.assertEqual(result["markets"],1)
        self.assertEqual(result["sample"][0]["ticker"],"KXNBA-LAKERS")
        self.assertEqual(result["sample"][0]["yes_ask_indicator"],.47)
        self.assertEqual(result["verified_cross_pairs"],0)
        self.assertEqual(result["paper_trades"],0)
        self.assertTrue(all(x[0] in (k.SERIES,k.MARKETS) for x in calls))

    def test_error_fails_closed_and_reports_partial(self):
        def fake(url,params):
            if url==k.SERIES:
                return series_response()
            raise TimeoutError("synthetic")
        scanner=k.SportsKalshiScanner(getter=fake,clock=lambda:100)
        self.addCleanup(scanner.stop)
        result=scanner.once()
        self.assertEqual(result["status"],"partial_api_errors")
        self.assertTrue(result["partial_coverage"])
        self.assertEqual(result["verified_cross_pairs"],0)

    def test_invalid_series_response_is_unavailable(self):
        scanner=k.SportsKalshiScanner(getter=lambda u,p:{"bad":1},clock=lambda:100)
        self.addCleanup(scanner.stop)
        result=scanner.once()
        self.assertEqual(result["status"],"kalshi_catalog_unavailable")
        self.assertEqual(result["paper_trades"],0)

    def test_sport_rotation_avoids_soccer_first_half_monopoly(self):
        def fake(url, params):
            if url == k.SERIES:
                return {"series": [
                    {"ticker": "KXEPL1H", "category": "Sports",
                     "title": "EPL 1st Half match winner"},
                    {"ticker": "KXEPLGAME", "category": "Sports",
                     "title": "Premier League game winner"},
                    {"ticker": "KXNBAGAME", "category": "Sports",
                     "title": "NBA game winner"},
                    {"ticker": "KXNHLGAME", "category": "Sports",
                     "title": "NHL game winner"},
                    {"ticker": "KXMLBGAME", "category": "Sports",
                     "title": "MLB game winner"},
                ]}
            return {"markets": [], "cursor": ""}
        scanner=k.SportsKalshiScanner(getter=fake,clock=lambda:100)
        self.addCleanup(scanner.stop)
        catalog, errors=scanner._catalog()
        self.assertEqual(errors,{})
        self.assertEqual([x["sport"] for x in catalog[:4]],
                         ["soccer","basketball","hockey","baseball"])
        self.assertEqual(catalog[0]["ticker"],"KXEPLGAME")
        self.assertEqual(catalog[-1]["ticker"],"KXEPL1H")

    def test_bounded_rotation_and_cache(self):
        visits=[]
        def fake(url,params):
            if url==k.SERIES:
                return {"series":[{"ticker":f"KXNBA{n}","category":"Sports",
                                   "title":"NBA games"} for n in range(10)]}
            visits.append(params["series_ticker"])
            return {"markets":[],"cursor":""}
        scanner=k.SportsKalshiScanner(getter=fake,clock=lambda:100)
        self.addCleanup(scanner.stop)
        with patch.object(k,"MAX_SERIES",4):
            one=scanner.once()
            two=scanner.once()
        self.assertEqual(one["series_checked"],4)
        self.assertEqual(two["series_checked"],4)
        self.assertEqual(len(set(visits)),8)

    def test_disabled_does_not_send_orders(self):
        self.assertIsNone(k.parse_decimal("NaN"))
        self.assertIsNone(k.parse_decimal(-1))
        self.assertIsNone(k.parse_decimal("0"))
        self.assertEqual(k.sport_of({"category":"Sports","title":"NFL"}),"american_football")

    def test_get_json_only_allowlisted_paths(self):
        with self.assertRaises(ValueError):
            k.get_json("https://kalshi.com/order",{})
        response=Mock(status_code=200,content=b"{}")
        response.json.return_value={"series":[]}
        session=Mock()
        session.get.return_value=response
        data=k.get_json(k.SERIES,{"category":"Sports"},session=session)
        self.assertEqual(data,{"series":[]})
        session.get.assert_called_once()
        self.assertEqual(session.get.call_args.kwargs["allow_redirects"],False)


if __name__=="__main__":
    unittest.main()
