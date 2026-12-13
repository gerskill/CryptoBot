"""Repli `gmgn token info` branché sur le VRAI client GmgnAPI (seul le sous-processus est doublé).

Bug du 2026-11-22 (corrigé par gerskill/CryptoBot#44) : `GmgnAPI.blocked_seconds_remaining` est une
PROPRIÉTÉ, le repli l'appelait comme une fonction, le TypeError était avalé et le repli sautait à
chaque cycle (0 entrée sur 246 complétée par token info). Le faux client des tests l'avait en
méthode : les tests passaient, la production ne marchait pas.

Ici, aucun faux client : `ScanPipeline._repli_manipulation` parle au vrai `GmgnAPI`, dont seul
`subprocess.run` est remplacé. Si la forme du client change à nouveau (propriété, nom, cache,
gestion du 429), ces tests le voient. Aucun appel réseau, aucun binaire `gmgn-cli` requis.
"""

import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import pipeline
from src.apis import gmgn as gmgn_module
from src.apis.gmgn import GmgnAPI
from src.core.models import Candidate

# Extrait réel de `gmgn-cli token info --raw` (PushCoin, 2026-11-22) : valeurs numériques en texte.
INFO_REELLE = {
    "holder_count": 9236,
    "stat": {"top_rat_trader_percentage": "0", "top_bundler_trader_percentage": "0.3791",
             "top_entrapment_trader_percentage": "0.0001", "bot_degen_count": 2},
    "wallet_tags_stat": {"sniper_wallets": 39, "bundler_wallets": 30},
}

MESSAGE_BAN = "HTTP 429 code=429 error=RATE_LIMIT_BANNED (~120s remaining)"


def candidat(adresse="mint1", **champs):
    base = {"token_address": adresse, "symbol": "TOK", "name": "TOK", "chain": "solana",
            "price_usd": 1.0, "liquidity_usd": 50000, "volume_1h": 20000}
    base.update(champs)
    return Candidate(**base)


def sortie_ok(data=INFO_REELLE):
    return SimpleNamespace(returncode=0, stdout=json.dumps({"code": 0, "data": data}), stderr="")


def sortie_429():
    return SimpleNamespace(returncode=1, stdout="", stderr=MESSAGE_BAN)


class CliDouble:
    """Remplace `subprocess.run` : rend les réponses dans l'ordre et note l'adresse demandée."""

    def __init__(self, *reponses):
        self.reponses = list(reponses)
        self.adresses = []

    def __call__(self, commande, **_kwargs):
        self.adresses.append(commande[commande.index("--address") + 1])
        reponse = self.reponses.pop(0) if len(self.reponses) > 1 else self.reponses[0]
        return reponse


class BaseClientReel(unittest.TestCase):
    def setUp(self):
        # `enabled=False` à la construction : ni `gmgn-cli config --check`, ni binaire requis.
        self.client = GmgnAPI(enabled=False)
        self.client.enabled = True
        self.client.binary = "gmgn-cli"
        self.p = object.__new__(pipeline.ScanPipeline)
        self.p.gmgn = self.client
        # L'espacement minimal entre appels dort 0,3 s : inutile en test.
        patch_sommeil = mock.patch.object(gmgn_module.time, "sleep", lambda _s: None)
        patch_sommeil.start()
        self.addCleanup(patch_sommeil.stop)

    def brancher(self, cli):
        patch_cli = mock.patch.object(gmgn_module.subprocess, "run", cli)
        patch_cli.start()
        self.addCleanup(patch_cli.stop)
        return cli


class TestReplisSurLeVraiClient(BaseClientReel):
    def test_le_repli_tourne_avec_la_propriete_du_vrai_client(self):
        """Le bug de #44 : avec le vrai client, le repli ne tournait JAMAIS. Il doit compléter."""
        cli = self.brancher(CliDouble(sortie_ok()))
        c = self.p._repli_manipulation([candidat()])[0]
        self.assertEqual(cli.adresses, ["mint1"])
        self.assertEqual(c.bundler_rate, 0.3791)
        self.assertEqual(c.insider_rate, 0.0)  # "0" en texte : une vraie valeur, pas une absence
        self.assertEqual(c.entrapment_ratio, 0.0001)
        self.assertEqual(c.sniper_count, 39)
        self.assertEqual(c.holders, 9236)
        self.assertTrue(c.holders_is_exact)
        self.assertEqual(c.manipulation_source, "gmgn_token_info")

    def test_la_commande_envoyee_est_token_info_en_lecture_seule(self):
        appels = []

        def cli(commande, **_kwargs):
            appels.append(commande)
            return sortie_ok()

        self.brancher(cli)
        self.p._repli_manipulation([candidat()])
        self.assertEqual(appels[0][1:5], ["token", "info", "--address", "mint1"])
        self.assertIn("--raw", appels[0])

    def test_le_cache_evite_de_redemander_le_meme_token_au_cycle_suivant(self):
        cli = self.brancher(CliDouble(sortie_ok()))
        self.p._repli_manipulation([candidat()])
        c = self.p._repli_manipulation([candidat()])[0]  # cycle suivant, même token, nouveau candidat
        self.assertEqual(cli.adresses, ["mint1"])
        self.assertEqual(c.bundler_rate, 0.3791)

    def test_le_plafond_par_cycle_tient_avec_le_vrai_client(self):
        cli = self.brancher(CliDouble(sortie_ok()))
        lot = [candidat(f"mint{i}") for i in range(pipeline.REPLI_MANIPULATION_MAX_PAR_CYCLE + 3)]
        sortie = self.p._repli_manipulation(lot)
        self.assertEqual(len(cli.adresses), pipeline.REPLI_MANIPULATION_MAX_PAR_CYCLE)
        self.assertEqual([c.token_address for c in sortie], [c.token_address for c in lot])


class TestBlocageDuVraiClient(BaseClientReel):
    def test_client_en_pause_de_quota_aucun_sous_processus(self):
        cli = self.brancher(CliDouble(sortie_ok()))
        self.client._blocked_until = gmgn_module.time.time() + 60
        self.assertGreater(self.client.blocked_seconds_remaining, 0)
        c = self.p._repli_manipulation([candidat(), candidat("mint2")])[0]
        self.assertEqual(cli.adresses, [])
        self.assertIsNone(c.bundler_rate)
        self.assertIsNone(c.manipulation_source)

    def test_un_429_en_cours_de_cycle_arrete_les_appels_suivants(self):
        """Continuer pendant le ban le prolonge (doc GMGN) : après un 429, plus aucun appel."""
        cli = self.brancher(CliDouble(sortie_ok(), sortie_429(), sortie_ok()))
        lot = [candidat(f"mint{i}") for i in range(pipeline.REPLI_MANIPULATION_MAX_PAR_CYCLE)]
        sortie = self.p._repli_manipulation(lot)
        self.assertEqual(cli.adresses, ["mint0", "mint1"])  # le 3e et le 4e ne partent pas
        self.assertGreater(self.client.blocked_seconds_remaining, 100)
        self.assertEqual(self.client.skipped_while_banned, len(lot) - 2)
        self.assertEqual(sortie[0].manipulation_source, "gmgn_token_info")
        for c in sortie[1:]:  # donnée absente : candidat intact, jamais rejeté pour ça
            self.assertIsNone(c.bundler_rate)
            self.assertIsNone(c.rejected_reason)
        self.assertEqual(len(sortie), len(lot))

    def test_un_429_metier_avec_code_retour_zero_bloque_aussi(self):
        """Le CLI rend parfois exit 0 avec `code: 429` dans le JSON."""
        refus = SimpleNamespace(returncode=0, stdout=json.dumps({"code": 429, "msg": "(~90s remaining)"}),
                                stderr="")
        cli = self.brancher(CliDouble(refus, sortie_ok()))
        sortie = self.p._repli_manipulation([candidat("a"), candidat("b")])
        self.assertEqual(cli.adresses, ["a"])
        self.assertGreater(self.client.blocked_seconds_remaining, 80)
        self.assertIsNone(sortie[0].bundler_rate)

    def test_le_cycle_suivant_pendant_le_ban_ne_tente_rien(self):
        cli = self.brancher(CliDouble(sortie_429()))
        self.p._repli_manipulation([candidat("a")])
        self.p._repli_manipulation([candidat("b"), candidat("c")])
        self.assertEqual(cli.adresses, ["a"])

    def test_le_repli_reprend_quand_le_ban_expire(self):
        cli = self.brancher(CliDouble(sortie_429(), sortie_ok()))
        self.p._repli_manipulation([candidat("a")])
        self.client._blocked_until = gmgn_module.time.time() - 1  # échéance passée
        self.assertEqual(self.client.blocked_seconds_remaining, 0.0)
        c = self.p._repli_manipulation([candidat("b")])[0]
        self.assertEqual(cli.adresses, ["a", "b"])
        self.assertEqual(c.bundler_rate, 0.3791)

    def test_une_panne_du_binaire_ne_fait_pas_tomber_le_cycle(self):
        def cli(_commande, **_kwargs):
            raise OSError("gmgn-cli introuvable")

        self.brancher(cli)
        sortie = self.p._repli_manipulation([candidat()])
        self.assertEqual(len(sortie), 1)
        self.assertIsNone(sortie[0].bundler_rate)

    def test_cle_refusee_desactive_le_client_et_le_repli(self):
        refus = SimpleNamespace(returncode=1, stdout="", stderr="AUTH_KEY_INVALID")
        cli = self.brancher(CliDouble(refus))
        self.p._repli_manipulation([candidat("a"), candidat("b")])
        self.assertFalse(self.client.enabled)
        self.assertEqual(cli.adresses, ["a"])
        self.p._repli_manipulation([candidat("c")])
        self.assertEqual(cli.adresses, ["a"])


class TestSondeDeBlocageTolerante(unittest.TestCase):
    """La lecture de `blocked_seconds_remaining` ne doit ni lever, ni appeler GMGN à l'aveugle."""

    def _client(self, bloque):
        appels = []
        client = SimpleNamespace(enabled=True, blocked_seconds_remaining=bloque,
                                 token_info=lambda a: appels.append(a) or INFO_REELLE)
        p = object.__new__(pipeline.ScanPipeline)
        p.gmgn = client
        return p, appels

    def test_valeur_illisible_on_s_abstient_sans_lever(self):
        for bloque in ("pas un nombre", object()):
            p, appels = self._client(bloque)
            self.assertEqual(len(p._repli_manipulation([candidat()])), 1)
            self.assertEqual(appels, [])

    def test_valeur_absente_ou_nulle_vaut_non_bloque(self):
        for bloque in (None, 0, 0.0, "0"):
            p, appels = self._client(bloque)
            p._repli_manipulation([candidat()])
            self.assertEqual(appels, ["mint1"], msg=repr(bloque))

    def test_ancienne_forme_en_methode_toujours_comprise(self):
        p, appels = self._client(lambda: 30.0)
        p._repli_manipulation([candidat()])
        self.assertEqual(appels, [])
        p, appels = self._client(lambda: 0.0)
        p._repli_manipulation([candidat()])
        self.assertEqual(appels, ["mint1"])


if __name__ == "__main__":
    unittest.main()
