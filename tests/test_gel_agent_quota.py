"""Gel de mesure : l'agent de quota ne touche plus aux paramètres d'un témoin figé.

Mesuré le 2026-11-28 à 17:20 UTC, en plein gel (`learning: false` sur tous les
bras) : l'agent de quota Twitter a remonté `scan.social_max_lookups_per_cycle`
de 0 à 1 dans `config/params.json`, le fichier de paramètres du témoin. La
décision du gel était de ne plus dépendre de Twitter. Verrouillé ici : tant que
le témoin n'apprend pas, l'agent de quota n'est même pas consulté.
"""

import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import src.main as main_module


class FauxQuota:
    def __init__(self):
        self.appels = 0

    def recalibrate(self, budgets):
        self.appels += 1
        return ["scan.social_max_lookups_per_cycle desserré"]


def bot(apprend):
    b = object.__new__(main_module.AlphaLoop)
    b.cycle_count = main_module.INACTIVITY_CHECK_EVERY  # un cycle où l'agent passe d'ordinaire
    b.quota_agent = FauxQuota()
    b.budgets = {}
    b.baseline = SimpleNamespace(learning=object() if apprend else None)
    return b


class TestGelAgentQuota(unittest.TestCase):
    def test_temoin_fige_aucun_ajustement(self):
        b = bot(apprend=False)
        b._recalibrate_quota()
        self.assertEqual(b.quota_agent.appels, 0)

    def test_temoin_qui_apprend_ajustement_comme_avant(self):
        b = bot(apprend=True)
        b._recalibrate_quota()
        self.assertEqual(b.quota_agent.appels, 1)

    def test_hors_cadence_aucun_ajustement(self):
        b = bot(apprend=True)
        b.cycle_count += 1
        b._recalibrate_quota()
        self.assertEqual(b.quota_agent.appels, 0)


if __name__ == "__main__":
    unittest.main()
