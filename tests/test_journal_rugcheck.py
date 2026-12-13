"""Chaque rejet RugCheck laisse une ligne parsable dans logs/bot.log.

Bug verrouillé (mesure du 2026-11-28) : seuls les 5 premiers rejets d'un bras
s'affichaient, en mode verbeux seulement, et un rejet critique rejoué depuis le
cache d'audit ne s'affichait jamais. Le « 0 rejet RugCheck » lu dans bot.log
ne prouvait donc rien.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.apis.rugcheck import RugCheckReport
from src.core.cache import TokenCache
from src.core.journal_rugcheck import (
    PREFIXE,
    JournalRejetsRugCheck,
    formater,
    lire_ligne,
    type_rejet,
)
from src.core.params import ParamsStore
from src.pipeline import ScanPipeline
from tests.test_pipeline_split import BASE_PARAMS, Disabled, candidate


class Horloge:
    def __init__(self, t=1_765_635_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeRugCheck:
    enabled = True

    def __init__(self, report):
        self.report = report
        self.appels = 0

    def get_report(self, _address):
        self.appels += 1
        return self.report


def rapport_critique(score=12.0):
    return RugCheckReport(
        safety_score=score, raw_risk_score=100 - score,
        risks=("Mint Authority still enabled",), has_critical_risk=True,
    )


def rejets(sortie: str) -> list[dict]:
    return [r for r in (lire_ligne(l) for l in sortie.splitlines()) if r is not None]


class TestFormat(unittest.TestCase):
    def test_aller_retour(self):
        ligne = formater(
            token="Mint111", symbole="ÉLAN", type_="score", score=40.0, seuil=70,
            bras="sniper", raison="rugcheck 40.0 < 70", ts=0,
        )
        self.assertTrue(ligne.startswith(PREFIXE))
        champs = lire_ligne(ligne)
        self.assertEqual(champs["token"], "Mint111")
        self.assertEqual(champs["symbole"], "ÉLAN")
        self.assertEqual(champs["type"], "score")
        self.assertEqual(champs["score"], 40.0)
        self.assertEqual(champs["seuil"], 70)
        self.assertEqual(champs["bras"], "sniper")
        self.assertEqual(champs["ts"], "1970-01-01T00:00:00+00:00")

    def test_une_seule_ligne_meme_avec_guillemets_et_retour(self):
        ligne = formater(token="M", symbole='a"b\nc', type_="critique", score=None,
                         seuil=None, bras="*", raison="risque critique RugCheck : ('x',)")
        self.assertNotIn("\n", ligne)
        self.assertEqual(lire_ligne(ligne)["symbole"], 'a"b\nc')

    def test_lignes_etrangeres_ignorees(self):
        self.assertIsNone(lire_ligne("[Pipeline] 3 retenus / 2 rejetés"))
        self.assertIsNone(lire_ligne(PREFIXE + "pas du json"))

    def test_prefixe_horodate_par_launchd_ou_autre(self):
        ligne = "2026-12-13 14:00:00 " + formater(
            token="M", symbole="S", type_="score", score=1.0, seuil=70, bras="x", raison="r")
        self.assertEqual(lire_ligne(ligne)["token"], "M")

    def test_type_rejet_suit_les_raisons_du_pipeline(self):
        self.assertEqual(type_rejet("risque critique RugCheck : ('Honeypot',)"), "critique")
        self.assertEqual(type_rejet("rugcheck 40.0 < 70"), "score")
        self.assertIsNone(type_rejet("holders 3 < 75"))
        self.assertIsNone(type_rejet(None))


class TestDedoublonnage(unittest.TestCase):
    def _journal(self):
        lignes, horloge = [], Horloge()
        return JournalRejetsRugCheck(900, ecrire=lignes.append, horloge=horloge), lignes, horloge

    def test_meme_rejet_une_fois_par_fenetre(self):
        j, lignes, h = self._journal()
        args = {"token": "M", "symbole": "S", "raison": "rugcheck 40 < 70",
                "score": 40.0, "seuil": 70, "bras": "b"}
        self.assertTrue(j.noter(**args))
        h.t += 90
        self.assertFalse(j.noter(**args), "un token surveillé repasse toutes les 90 s")
        h.t += 900
        self.assertTrue(j.noter(**args), "nouvel audit après la fenêtre : nouvelle ligne")
        self.assertEqual(len(lignes), 2)

    def test_bras_distincts_chacun_sa_ligne(self):
        j, lignes, _ = self._journal()
        for bras in ("sniper", "scalp"):
            j.noter(token="M", symbole="S", raison="rugcheck 40 < 70", score=40.0, seuil=70, bras=bras)
        self.assertEqual([lire_ligne(l)["bras"] for l in lignes], ["sniper", "scalp"])

    def test_rejet_hors_rugcheck_jamais_ecrit(self):
        j, lignes, _ = self._journal()
        self.assertFalse(j.noter(token="M", symbole="S", raison="holders 3 < 75", score=None))
        self.assertEqual(lignes, [])


class TestEcrituresConcurrentes(unittest.TestCase):
    """Le pool de `_enrich_one` écrit depuis plusieurs threads à la fois."""

    def test_lignes_jamais_entremelees(self):
        class Lent(io.StringIO):
            def write(self, texte):
                # Force un changement de thread entre deux écritures.
                time.sleep(0)
                return super().write(texte)

        sortie = Lent()
        journal = JournalRejetsRugCheck(900)

        def travail(i):
            journal.noter(token=f"M{i}", symbole="S", raison="risque critique RugCheck : x",
                          score=1.0)

        with contextlib.redirect_stdout(sortie):
            fils = [threading.Thread(target=travail, args=(i,)) for i in range(50)]
            for f in fils:
                f.start()
            for f in fils:
                f.join()
        lignes = sortie.getvalue().splitlines()
        self.assertEqual(len(lignes), 50)
        self.assertEqual({lire_ligne(l)["token"] for l in lignes}, {f"M{i}" for i in range(50)})


class TestPipeline(unittest.TestCase):
    def _pipeline(self, rugcheck):
        tmp = tempfile.mkdtemp()
        params_path = os.path.join(tmp, "params.json")
        with open(params_path, "w", encoding="utf-8") as fh:
            json.dump(BASE_PARAMS, fh)
        return ScanPipeline(
            params=ParamsStore(params_path),
            cache=TokenCache(os.path.join(tmp, "cache.json")),
            dex=None, helius=Disabled(), rugcheck=rugcheck, gmgn=None,
        )

    def test_rejet_critique_ecrit_a_l_audit_frais_puis_pas_depuis_le_cache(self):
        rugcheck = FakeRugCheck(rapport_critique(score=12.0))
        pipeline = self._pipeline(rugcheck)
        sortie = io.StringIO()
        with contextlib.redirect_stdout(sortie):
            premier = pipeline._enrich_one(candidate("RUG"), BASE_PARAMS["filters"])
            second = pipeline._enrich_one(candidate("RUG"), BASE_PARAMS["filters"])
        self.assertEqual(rugcheck.appels, 1, "le second passage vient du cache")
        self.assertTrue(premier.rejected_reason.startswith("risque critique RugCheck"))
        self.assertEqual(second.rejected_reason, premier.rejected_reason)
        lignes = rejets(sortie.getvalue())
        self.assertEqual(len(lignes), 1)
        self.assertEqual(lignes[0]["token"], "addr_RUG")
        self.assertEqual(lignes[0]["type"], "critique")
        self.assertEqual(lignes[0]["score"], 12.0)
        self.assertEqual(lignes[0]["bras"], "*")
        self.assertIn("Mint Authority", lignes[0]["raison"])

    def test_rejet_de_score_ecrit_meme_sans_verbose_et_au_dela_de_5(self):
        pipeline = self._pipeline(Disabled())
        seuil = BASE_PARAMS["filters"].get("min_rugcheck_score", 70)
        lot = [candidate(f"T{i}").with_fields(rugcheck_score=float(seuil) - 10)
               for i in range(8)]
        sortie = io.StringIO()
        with contextlib.redirect_stdout(sortie):
            _, rejetes = pipeline._apply_security_filters(
                lot, BASE_PARAMS["filters"], label=" [sniper]", verbose=False)
        self.assertEqual(len(rejetes), 8)
        lignes = rejets(sortie.getvalue())
        self.assertEqual(len(lignes), 8, "un rejet = une ligne, plus de plafond à 5")
        self.assertEqual({l["token"] for l in lignes}, {f"addr_T{i}" for i in range(8)})
        self.assertTrue(all(l["type"] == "score" and l["bras"] == "sniper"
                            and l["seuil"] == seuil and l["score"] == seuil - 10 for l in lignes))

    def test_bras_temoin_nomme(self):
        pipeline = self._pipeline(Disabled())
        sortie = io.StringIO()
        with contextlib.redirect_stdout(sortie):
            pipeline._apply_security_filters(
                [candidate("T").with_fields(rugcheck_score=1.0)], BASE_PARAMS["filters"],
                label="", verbose=False)
        self.assertEqual(rejets(sortie.getvalue())[0]["bras"], "temoin")

    def test_autres_rejets_ne_produisent_aucune_ligne_rugcheck(self):
        pipeline = self._pipeline(Disabled())
        sortie = io.StringIO()
        with contextlib.redirect_stdout(sortie):
            _, rejetes = pipeline._apply_security_filters(
                [candidate("PAUVRE", liquidity=1.0)], BASE_PARAMS["filters"], verbose=False)
        self.assertEqual(len(rejetes), 1)
        self.assertEqual(rejets(sortie.getvalue()), [])

    def test_le_verdict_ne_change_pas(self):
        """Journaliser ne doit ni ajouter ni retirer un rejet."""
        pipeline = self._pipeline(Disabled())
        lot = [candidate("OK"), candidate("BAS").with_fields(rugcheck_score=1.0)]
        with contextlib.redirect_stdout(io.StringIO()):
            gardes, rejetes = pipeline._apply_security_filters(
                lot, BASE_PARAMS["filters"], verbose=False)
        self.assertEqual([c.symbol for c in gardes], ["OK"])
        self.assertEqual([c.symbol for c in rejetes], ["BAS"])


if __name__ == "__main__":
    unittest.main()
