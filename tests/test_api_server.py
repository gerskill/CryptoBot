"""API du dashboard — trois défauts trouvés en vérifiant une courbe d'équité.

CONTEXTE. Le dashboard affichait $5 944,95 dans l'en-tête mais $5 992,06 au
point le plus récent de la courbe d'équité — un écart visible directement sur
une capture d'écran envoyée par l'utilisateur. En creusant :

  1. `/api/shadow` calculait `total` sur des lignes DÉJÀ tronquées par
     `limit` (défaut 100). Affichait « 100 jugés » en plafond structurel,
     quelle que soit la taille réelle du journal (730 lignes mesurées).
  2. `/api/trades?arm=all` faisait la même chose pour reconstruire la courbe :
     `limit=100` sur 210+ trades réels, donc les ~110 plus anciens
     n'existaient pas pour le calcul cumulatif.
  3. `arm=all` mélangeait des bras DÉSACTIVÉS (4 trades réels sur disque)
     alors qu'ils sont invisibles partout ailleurs dans le dashboard
     — `load_manifest()` ne filtre pas `enabled`, contrairement à
     `bootstrap_arms()`.
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import settings  # noqa: E402


class ApiTestCase(unittest.TestCase):
    """Redirige tous les chemins vers un dossier jetable, comme ArmsTestCase."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = {
            key: getattr(settings, key)
            for key in ("PARAMS_PATH", "TRADES_LOG_PATH", "SHADOW_LOG_PATH",
                        "STRATEGIES_PATH", "ARMS_CONFIG_DIR", "ARMS_DATA_DIR")
        }
        settings.PARAMS_PATH = os.path.join(self.tmp, "params.json")
        settings.TRADES_LOG_PATH = os.path.join(self.tmp, "trades_log.jsonl")
        settings.SHADOW_LOG_PATH = os.path.join(self.tmp, "shadow_log.jsonl")
        settings.STRATEGIES_PATH = os.path.join(self.tmp, "strategies.json")
        settings.ARMS_CONFIG_DIR = os.path.join(self.tmp, "arms_config")
        settings.ARMS_DATA_DIR = os.path.join(self.tmp, "arms_data")
        with open(settings.PARAMS_PATH, "w", encoding="utf-8") as fh:
            json.dump({"version": "test"}, fh)
        # Importé APRÈS la redirection : le module lit certains chemins au
        # niveau global au premier import, mais les fonctions elles-mêmes
        # relisent `settings.X` à l'appel — sûr de réimporter à chaque test.
        import importlib

        import api.server as server_module
        importlib.reload(server_module)
        self.server = server_module

    def tearDown(self):
        for key, value in self._saved.items():
            setattr(settings, key, value)

    def _manifest(self, arms):
        with open(settings.STRATEGIES_PATH, "w", encoding="utf-8") as fh:
            json.dump({"arms": arms}, fh)

    def _ecrire_jsonl(self, path, rows):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")

    def _trade(self, pid, arm_dir, ts, pnl):
        return {
            "position_id": pid, "token": pid, "pnl_usd": pnl, "pnl_pct": pnl,
            "timestamp_exit": ts, "is_final_exit": True,
        }


class TestShadowTotalNonTronque(ApiTestCase):
    def test_total_compte_tout_le_journal_pas_la_page_affichee(self):
        self._manifest([{"name": "baseline", "capital_pct": 1.0}])
        self._ecrire_jsonl(
            settings.SHADOW_LOG_PATH,
            [{"token": f"t{i}", "would_have_won": i % 5 == 0} for i in range(250)],
        )
        reponse = self.server.get_shadow(limit=100)
        self.assertEqual(reponse["total"], 250)

    def test_shadow_affiche_reste_borne_par_limit(self):
        self._manifest([{"name": "baseline", "capital_pct": 1.0}])
        self._ecrire_jsonl(
            settings.SHADOW_LOG_PATH,
            [{"token": f"t{i}", "would_have_won": False} for i in range(250)],
        )
        reponse = self.server.get_shadow(limit=100)
        self.assertEqual(len(reponse["shadow"]), 100)

    def test_missed_rate_se_calcule_sur_le_total_pas_la_page(self):
        """1 gagnant sur 250 doit rendre 0,4 %, pas un taux gonflé parce que
        le gagnant unique se trouve dans les 100 dernières lignes."""
        self._manifest([{"name": "baseline", "capital_pct": 1.0}])
        rows = [{"token": f"t{i}", "would_have_won": False} for i in range(250)]
        rows[-1]["would_have_won"] = True
        self._ecrire_jsonl(settings.SHADOW_LOG_PATH, rows)
        reponse = self.server.get_shadow(limit=100)
        self.assertEqual(reponse["missed"], 1)
        self.assertAlmostEqual(reponse["missed_rate"], 100 / 250, places=1)


class TestTradesEquitySeries(ApiTestCase):
    def test_equity_series_nest_jamais_tronquee(self):
        """LE BUG QUI CAUSAIT L'ÉCART VISIBLE SUR LA CAPTURE. `trades` peut
        rester borné, `equity_series` doit porter TOUT l'historique pour que
        la courbe reconstruite recolle avec le capital affiché."""
        self._manifest([{"name": "baseline", "capital_pct": 1.0}])
        rows = [self._trade(f"p{i}", None, f"2026-01-01T00:{i:02d}:00", 1.0)
                for i in range(150)]
        self._ecrire_jsonl(settings.TRADES_LOG_PATH, rows)

        reponse = self.server.get_trades(limit=100, arm="all")

        self.assertEqual(len(reponse["trades"]), 100)
        self.assertEqual(len(reponse["equity_series"]), 150)
        self.assertAlmostEqual(sum(reponse["equity_series"]), 150.0)

    def test_un_bras_desactive_est_exclu_de_arm_all(self):
        """Un bras désactivé avait 4 trades réels sur disque et restait
        invisible partout ailleurs dans le dashboard — sauf ici, où il se
        glissait dans la courbe et le tableau."""
        self._manifest([
            {"name": "baseline", "capital_pct": 0.7},
            {"name": "retire", "capital_pct": 0.3, "enabled": False},
        ])
        self._ecrire_jsonl(settings.TRADES_LOG_PATH, [
            self._trade("b1", None, "2026-01-01T00:00:00", 5.0),
        ])
        retire_path = settings.arm_paths("retire")["trades"]
        self._ecrire_jsonl(retire_path, [
            self._trade("n1", None, "2026-01-01T00:01:00", 999.0),
        ])

        reponse = self.server.get_trades(limit=100, arm="all")

        symboles = {row["position_id"] for row in reponse["trades"]}
        self.assertNotIn("n1", symboles)
        self.assertAlmostEqual(sum(reponse["equity_series"]), 5.0)

    def test_un_bras_desactive_reste_interrogeable_directement(self):
        """Exclu de `arm=all`, mais toujours consultable par son nom : les
        données d'un bras désactivé restent réelles, pas supprimées."""
        self._manifest([
            {"name": "baseline", "capital_pct": 0.7},
            {"name": "retire", "capital_pct": 0.3, "enabled": False},
        ])
        retire_path = settings.arm_paths("retire")["trades"]
        self._ecrire_jsonl(retire_path, [
            self._trade("n1", None, "2026-01-01T00:01:00", 42.0),
        ])
        reponse = self.server.get_trades(limit=100, arm="retire")
        self.assertEqual(len(reponse["trades"]), 1)

    def test_equity_series_est_dans_lordre_chronologique(self):
        self._manifest([{"name": "baseline", "capital_pct": 1.0}])
        self._ecrire_jsonl(settings.TRADES_LOG_PATH, [
            self._trade("p1", None, "2026-01-01T00:00:00", -3.0),
            self._trade("p2", None, "2026-01-01T00:01:00", 7.0),
        ])
        reponse = self.server.get_trades(limit=100, arm="all")
        self.assertEqual(reponse["equity_series"], [-3.0, 7.0])


if __name__ == "__main__":
    unittest.main()


class TestToutChiffreEstAttribuableAUnBras(ApiTestCase):
    """Le bug le plus coûteux du front : « le panneau affichait le témoin et
    le présentait comme le bot ».

    Une agrégation qui ne dit pas de quel bras elle parle est un mensonge
    d'interface, pas un détail de libellé — c'est ce qui a fait croire pendant
    des jours que le bot ne gagnait rien alors que cinq trades gagnants de
    `sniper` existaient. Ces tests verrouillent le contrat côté serveur : le
    front ne peut pas afficher un total sans savoir à qui il appartient,
    parce que la donnée porte toujours son bras.
    """

    def _deux_bras(self):
        self._manifest([
            {"name": "baseline", "capital_pct": 0.5},
            {"name": "sniper", "capital_pct": 0.5},
        ])
        self._ecrire_jsonl(settings.TRADES_LOG_PATH, [
            self._trade("b1", None, "2026-01-01T00:00:00", -3.0),
        ])
        self._ecrire_jsonl(settings.arm_paths("sniper")["trades"], [
            self._trade("s1", None, "2026-01-01T00:01:00", 12.0),
        ])

    def test_chaque_trade_porte_son_bras_en_mode_agrege(self):
        """Sans ce champ, un tableau « derniers trades » mélange sept
        stratégies sans que le lecteur puisse le savoir."""
        self._deux_bras()
        reponse = self.server.get_trades(limit=100, arm="all")

        self.assertTrue(reponse["trades"])
        for row in reponse["trades"]:
            self.assertIn("arm", row, f"trade sans bras : {row.get('position_id')}")
            self.assertTrue(row["arm"], "nom de bras vide")
        self.assertEqual(
            {row["arm"] for row in reponse["trades"]}, {"baseline", "sniper"}
        )

    def test_chaque_trade_porte_son_bras_meme_sur_un_seul_bras(self):
        """Le piège exact du bug d'origine : interroger un seul bras et
        présenter le résultat comme celui « du bot ». Le champ est là même
        quand il paraît redondant, pour que le front n'ait jamais à deviner.
        """
        self._deux_bras()
        reponse = self.server.get_trades(limit=100, arm="sniper")

        self.assertTrue(reponse["trades"])
        self.assertEqual({row["arm"] for row in reponse["trades"]}, {"sniper"})

    def test_la_courbe_et_le_tableau_couvrent_le_meme_perimetre(self):
        """L'écart de 47 $ entre l'en-tête et la courbe venait de deux
        périmètres différents servis dans la même réponse."""
        self._deux_bras()
        agrege = self.server.get_trades(limit=100, arm="all")
        temoin = self.server.get_trades(limit=100, arm="baseline")

        self.assertAlmostEqual(sum(agrege["equity_series"]), -3.0 + 12.0)
        self.assertAlmostEqual(sum(temoin["equity_series"]), -3.0)
        # Le total du témoin n'est PAS celui de la flotte : c'est précisément
        # la confusion que le panneau faisait.
        self.assertNotAlmostEqual(
            sum(agrege["equity_series"]), sum(temoin["equity_series"])
        )


class TestTradesRangeRapportHebdo(ApiTestCase):
    """Rapport hebdo : « cette semaine » affichait +192 $ alors que la vraie
    semaine était à environ -5 000 $. Il filtrait côté client les 100
    dernières positions de `/api/trades` (≈ 13 h avec 12 bras).
    `/api/trades/range` rend TOUTES les positions d'une période, sans limit."""

    def _deux_bras_beaucoup(self):
        self._manifest([
            {"name": "baseline", "capital_pct": 0.5},
            {"name": "sniper", "capital_pct": 0.5},
        ])
        base = [self._trade(f"b{i}", None, f"2026-10-0{5 + i % 5}T10:{i % 60:02d}:00+00:00", -1.0)
                for i in range(150)]
        snip = [self._trade(f"s{i}", None, f"2026-10-0{5 + i % 5}T11:{i % 60:02d}:00+00:00", 0.5)
                for i in range(150)]
        self._ecrire_jsonl(settings.TRADES_LOG_PATH, base)
        self._ecrire_jsonl(settings.arm_paths("sniper")["trades"], snip)

    def test_range_nest_pas_borne_a_100(self):
        self._deux_bras_beaucoup()
        reponse = self.server.get_trades_range(
            since="2026-10-04T22:00:00Z", until="2026-10-11T22:00:00Z", arm="all"
        )
        self.assertEqual(reponse["count"], 300)
        self.assertEqual(len(reponse["trades"]), 300)
        self.assertAlmostEqual(reponse["pnl_usd"], 150 * -1.0 + 150 * 0.5)
        self.assertEqual({r["arm"] for r in reponse["trades"]}, {"baseline", "sniper"})

    def test_derniers_trades_reste_borne_a_100(self):
        self._deux_bras_beaucoup()
        self.assertEqual(len(self.server.get_trades(limit=100, arm="all")["trades"]), 100)

    def test_bornes_since_inclus_until_exclu_avec_fuseau(self):
        """Lundi 00:00 Zurich (UTC+2) = dimanche 22:00 UTC : une sortie à
        dimanche 23:30 Zurich ne doit PAS compter, une à lundi 00:30 oui."""
        self._manifest([{"name": "baseline", "capital_pct": 1.0}])
        self._ecrire_jsonl(settings.TRADES_LOG_PATH, [
            self._trade("avant", None, "2026-10-04T21:30:00+00:00", 100.0),
            self._trade("pile", None, "2026-10-04T22:00:00+00:00", 1.0),
            self._trade("dedans", None, "2026-10-04T22:30:00+00:00", 2.0),
            self._trade("fin", None, "2026-10-11T22:00:00+00:00", 50.0),
        ])
        reponse = self.server.get_trades_range(
            since="2026-10-05T00:00:00+02:00", until="2026-10-12T00:00:00+02:00", arm="all"
        )
        self.assertEqual({r["position_id"] for r in reponse["trades"]}, {"pile", "dedans"})
        self.assertAlmostEqual(reponse["pnl_usd"], 3.0)

    def test_epoch_millisecondes_accepte(self):
        self._manifest([{"name": "baseline", "capital_pct": 1.0}])
        self._ecrire_jsonl(settings.TRADES_LOG_PATH, [
            self._trade("x", None, "2026-10-06T10:00:00+00:00", 4.0),
        ])
        # 2026-10-04T22:00:00Z en ms
        reponse = self.server.get_trades_range(since="1791151200000", arm="all")
        self.assertEqual(reponse["count"], 1)

    def test_bras_desactive_exclu(self):
        self._manifest([
            {"name": "baseline", "capital_pct": 1.0},
            {"name": "retire", "capital_pct": 0.0, "enabled": False},
        ])
        self._ecrire_jsonl(settings.arm_paths("retire")["trades"], [
            self._trade("n1", None, "2026-10-06T10:00:00+00:00", 999.0),
        ])
        reponse = self.server.get_trades_range(since="2026-10-04T22:00:00Z", arm="all")
        self.assertEqual(reponse["count"], 0)

    def test_since_illisible_400(self):
        from fastapi import HTTPException
        self._manifest([{"name": "baseline", "capital_pct": 1.0}])
        with self.assertRaises(HTTPException):
            self.server.get_trades_range(since="pas-une-date", arm="all")


def _asgi_get(app, path: str, query: str = "", headers: dict | None = None) -> tuple[int, dict]:
    """Appelle l'application FastAPI en ASGI pur (aucune dépendance httpx)."""
    import asyncio

    raw_headers = [(b"host", b"127.0.0.1")]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("latin-1"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8002),
    }
    status_code = 0
    body = bytearray()

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    asyncio.run(app(scope, receive, send))
    return status_code, json.loads(body.decode("utf-8")) if body else {}


class TestBearerAuthParams(ApiTestCase):
    """Authentification `/api/params` : uniquement `Authorization: Bearer`, jamais `?token=`."""

    def setUp(self):
        super().setUp()
        self._manifest([{"name": "baseline", "capital_pct": 1.0}])

    def test_missing_authorization_header_returns_401(self):
        from unittest import mock

        with mock.patch.object(self.server, "API_TOKEN", "super-secret"):
            status, _ = _asgi_get(self.server.app, "/api/params")
        self.assertEqual(status, 401)

    def test_query_string_token_is_rejected_with_401(self):
        from unittest import mock

        with mock.patch.object(self.server, "API_TOKEN", "super-secret"):
            status, _ = _asgi_get(self.server.app, "/api/params", query="token=super-secret")
        self.assertEqual(status, 401)

    def test_openapi_schema_does_not_declare_query_token(self):
        params = self.server.app.openapi()["paths"]["/api/params"]["get"].get("parameters", [])
        query_names = {p["name"] for p in params if p.get("in") == "query"}
        self.assertNotIn("token", query_names)

    def test_invalid_bearer_or_wrong_scheme_returns_401(self):
        from unittest import mock

        with mock.patch.object(self.server, "API_TOKEN", "super-secret"):
            for header in (
                "Bearer wrong-token",
                "Bearer ",
                "Basic super-secret",
                "Token super-secret",
                "super-secret",
            ):
                status, _ = _asgi_get(
                    self.server.app, "/api/params", headers={"Authorization": header}
                )
                self.assertEqual(status, 401, header)

    def test_non_ascii_bearer_returns_401_not_500(self):
        from unittest import mock
        from fastapi import HTTPException

        with mock.patch.object(self.server, "API_TOKEN", "super-secret"):
            with self.assertRaises(HTTPException) as ctx:
                self.server.get_params(authorization="Bearer jetón-é")
        self.assertEqual(ctx.exception.status_code, 401)

    def test_valid_bearer_header_returns_200(self):
        from unittest import mock

        with mock.patch.object(self.server, "API_TOKEN", "super-secret"):
            status, payload = _asgi_get(
                self.server.app,
                "/api/params",
                query="arm=baseline",
                headers={"Authorization": "Bearer super-secret"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["params"]["version"], "test")

    def test_no_api_token_configured_allows_local_access(self):
        from unittest import mock

        with mock.patch.object(self.server, "API_TOKEN", None):
            status, payload = _asgi_get(
                self.server.app, "/api/params", query="arm=baseline"
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["params"]["version"], "test")
