"""Offline diagnostics of sparse sports matches; no network or trade actions."""
import unittest
import monitor_v11 as monitor

class CoverageTests(unittest.TestCase):
    def test_denominators_and_rejection_reasons(self):
        stats = {
            "poly": {"markets":362,"complete":False,
                     "markets_by_sport":{"basketball":216,"hockey":71},
                     "contract_poly_soccer_rules_unrecognized":54},
            "sx": {"markets":609,"complete":True,
                   "markets_by_sport":{"soccer":492,"tennis":15},
                   "contract_sx_period_type_mismatch":170},
            "matching":{"matched_sx_market":43,"directions":86,
                        "no_poly_sport":517},
        }
        out=monitor.format_discovery_coverage(stats,catalog_games=43)
        for expected in ["Polymarket elegíveis: 362",
                         "SX.bet elegíveis: 609",
                         "soccer 492","Jogos comuns confirmados: 43",
                         "direções: 86","Poly não reconhecidas: 54",
                         "SX: 170","Sem par Polymarket por modalidade: 517",
                         "Catálogo incompleto","não são arbitragens"]:
            self.assertIn(expected,out)
    def test_empty_and_malformed_stats(self):
        text=monitor.format_discovery_coverage({})
        self.assertIn("N/D",text)
        self.assertNotIn("arbitragem garantida",text)

if __name__=="__main__":
    unittest.main()
