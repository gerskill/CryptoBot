"""Notifications Telegram : messages perdus en silence et rapport hors périmètre.

LES TROIS BUGS VERROUILLÉS ICI (diagnostic du 2026-12-13) :

1. Aucun symbole n'était échappé alors que les messages partent en
   `parse_mode=HTML`. `A&W` ou `<3` faisait refuser le message par Telegram ;
   dans le lot « 📋 Activité », un seul symbole fautif perdait les 25 lignes.
2. Le reporter journalisait `sent: true` même quand Telegram refusait :
   `TelegramNotifier.send` renvoie False, il ne lève pas.
3. Le « Rapport de flotte » comptait tout l'historique du journal, pas le
   compte courant de 100 $ par bras (PR #43) que montre le dashboard.
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.agents import _journal  # noqa: E402
from src.agents.telegram_reporter import TelegramReporterAgent  # noqa: E402
from src.notify.telegram import TelegramNotifier, esc, texte_brut  # noqa: E402


class FakePosition:
    def __init__(self, symbol):
        self.symbol = symbol
        self.size_usd = 20.0
        self.stop_loss_pct = -25
        self.remaining_fraction = 1.0


class TelegramQuiRefuse:
    """Imite `TelegramNotifier.send` : renvoie False, ne lève jamais."""

    def __init__(self):
        self.sent: list[str] = []

    def send(self, message: str) -> bool:
        self.sent.append(message)
        return False


class TestEchappementHtml(unittest.TestCase):
    def test_esc_neutralise_les_caracteres_html(self):
        self.assertEqual(esc("A&W<3>"), "A&amp;W&lt;3&gt;")

    def test_un_symbole_a_esperluette_est_echappe_dans_la_sortie(self):
        agent = TelegramReporterAgent(inner=None)
        agent.report_exit("sniper", FakePosition("A&W<3"), 5.0, "STOP_LOSS (-25%)", 3)
        self.assertIn("<b>A&amp;W&lt;3</b>", agent._batch[0])

    def test_le_palier_et_l_entree_echappent_aussi(self):
        class Envoi:
            def __init__(self):
                self.sent = []

            def send(self, m):
                self.sent.append(m)
                return True

        envoi = Envoi()
        agent = TelegramReporterAgent(inner=envoi)
        agent.report_entry("sniper", FakePosition("<script>"))
        agent.report_milestone("sniper", FakePosition("<script>"), 60.0, 50.0)
        self.assertIn("&lt;script&gt;", agent._batch[0])
        self.assertIn("&lt;script&gt;", envoi.sent[0])
        self.assertNotIn("<script>", envoi.sent[0])

    def test_texte_brut_retire_les_balises_et_rend_les_caracteres(self):
        self.assertEqual(texte_brut("🟢 <b>A&amp;W</b> <i>x</i>"), "🟢 A&W x")


class TestRepliSansHtml(unittest.TestCase):
    def _reponse(self, corps):
        rep = mock.Mock()
        rep.json.return_value = corps
        return rep

    def test_un_html_refuse_est_renvoye_en_texte_brut(self):
        notifier = TelegramNotifier("jeton", "42")
        refus = {"ok": False, "description": "Bad Request: can't parse entities: ..."}
        notifier.session = mock.Mock()
        notifier.session.get.side_effect = [
            self._reponse(refus), self._reponse({"ok": True, "result": {}}),
        ]
        self.assertTrue(notifier.send("🟢 <b>A&W</b>"))
        second = notifier.session.get.call_args_list[1].kwargs["params"]
        self.assertNotIn("parse_mode", second)
        self.assertEqual(second["text"], "🟢 A&W")

    def test_une_autre_erreur_ne_declenche_pas_de_repli(self):
        notifier = TelegramNotifier("jeton", "42")
        notifier.session = mock.Mock()
        notifier.session.get.return_value = self._reponse(
            {"ok": False, "description": "Forbidden: bot was blocked by the user"}
        )
        self.assertFalse(notifier.send("salut"))
        self.assertEqual(notifier.session.get.call_count, 1)


class TestJournalFidele(unittest.TestCase):
    def test_un_refus_de_telegram_est_journalise_non_envoye(self):
        log = os.path.join(tempfile.mkdtemp(), "telegram_reporter_log.jsonl")
        envoye = TelegramReporterAgent(inner=TelegramQuiRefuse(), log_path=log).report_exit(
            "sniper", FakePosition("GOONER"), 107.0, "TAKE_PROFIT_2", 10
        )
        self.assertFalse(envoye)
        self.assertFalse(_journal.read(log)[0]["sent"])


class TestRapportSurLeCompteCourant(unittest.TestCase):
    def test_l_ancien_historique_ne_compte_pas(self):
        class Journal:
            def read_positions(self):
                return [
                    {"position_id": "vieux", "pnl_usd": -500.0, "compte": "ancien"},
                    {"position_id": "neuf", "pnl_usd": 3.0, "compte": "courant"},
                ]

        class Portefeuille:
            def _lignes_du_compte(self, rows):
                return [r for r in rows if r["compte"] == "courant"]

        bras = type("A", (), {})()
        bras.name = "sniper"
        bras.journal = Journal()
        bras.portfolio = Portefeuille()

        class Envoi:
            def __init__(self):
                self.sent = []

            def send(self, m):
                self.sent.append(m)
                return True

        envoi = Envoi()
        TelegramReporterAgent(inner=envoi).report_periodic([bras], force=True)
        message = envoi.sent[0]
        self.assertIn("compte courant", message)
        self.assertIn("1 trades", message)
        self.assertNotIn("-500", message)


if __name__ == "__main__":
    unittest.main()
