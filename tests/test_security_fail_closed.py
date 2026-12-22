"""Fail-closed security filtering on missing RugCheck / mint / freeze data."""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.core.cache import TokenCache  # noqa: E402
from src.core.funnel import _est_securite  # noqa: E402
from src.core.learning import RELAXATIONS  # noqa: E402
from src.core.models import Candidate  # noqa: E402
from src.core.params import ParamsStore  # noqa: E402
from src.core.shadow import reason_family  # noqa: E402
from src.pipeline import ScanPipeline  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _cand(**overrides) -> Candidate:
    base = dict(
        token_address="mint_sec",
        symbol="SEC",
        name="Sec",
        chain="solana",
        price_usd=1.0,
        liquidity_usd=80_000.0,
        volume_1h=30_000.0,
        age_hours=3.0,
        holders=200,
        rugcheck_score=95.0,
        mint_authority_revoked=True,
        freeze_authority_revoked=True,
        top_holder_pct=10.0,
        dev_wallet_pct=1.0,
        lp_locked_pct=100.0,
    )
    base.update(overrides)
    return Candidate(**base)


def _pipeline() -> ScanPipeline:
    return object.__new__(ScanPipeline)


class TestSecurityFailClosed(unittest.TestCase):
    def test_valid_security_data_passes(self):
        self.assertIsNone(_pipeline()._rejection_reason(_cand(), {"min_rugcheck_score": 70}))

    def test_missing_rugcheck_score_is_rejected_fail_closed(self):
        reason = _pipeline()._rejection_reason(_cand(rugcheck_score=None), {"min_rugcheck_score": 70})
        self.assertIsNotNone(reason)
        self.assertIn("rugcheck", reason.lower())
        self.assertEqual(reason_family(reason), "rugcheck")
        self.assertTrue(_est_securite(reason))
        self.assertNotIn(reason_family(reason), RELAXATIONS)

    def test_default_filters_without_explicit_threshold_still_reject_missing_rugcheck(self):
        reason = _pipeline()._rejection_reason(_cand(rugcheck_score=None), {})
        self.assertIsNotNone(reason)
        self.assertEqual(reason_family(reason), "rugcheck")

    def test_low_rugcheck_score_still_rejected(self):
        reason = _pipeline()._rejection_reason(_cand(rugcheck_score=50.0), {"min_rugcheck_score": 70})
        self.assertEqual(reason, "rugcheck 50.0 < 70")

    def test_zero_rugcheck_score_is_rejected_as_below_threshold(self):
        reason = _pipeline()._rejection_reason(_cand(rugcheck_score=0.0), {"min_rugcheck_score": 70})
        self.assertEqual(reason, "rugcheck 0.0 < 70")

    def test_missing_mint_authority_is_rejected_fail_closed(self):
        reason = _pipeline()._rejection_reason(_cand(mint_authority_revoked=None), {})
        self.assertIsNotNone(reason)
        self.assertIn("mint authority", reason.lower())
        self.assertEqual(reason_family(reason), "authority")
        self.assertTrue(_est_securite(reason))
        self.assertNotIn(reason_family(reason), RELAXATIONS)

    def test_active_mint_authority_is_rejected(self):
        reason = _pipeline()._rejection_reason(_cand(mint_authority_revoked=False), {})
        self.assertEqual(reason, "mint authority active")

    def test_missing_freeze_authority_is_rejected_fail_closed(self):
        reason = _pipeline()._rejection_reason(_cand(freeze_authority_revoked=None), {})
        self.assertIsNotNone(reason)
        self.assertIn("freeze authority", reason.lower())
        self.assertEqual(reason_family(reason), "authority")
        self.assertTrue(_est_securite(reason))

    def test_active_freeze_authority_is_rejected(self):
        reason = _pipeline()._rejection_reason(_cand(freeze_authority_revoked=False), {})
        self.assertEqual(reason, "freeze authority active")

    def test_explicit_opt_out_disables_rugcheck_and_authority_gates(self):
        filters = {"min_rugcheck_score": 0, "require_authorities_revoked": False}
        c = _cand(rugcheck_score=None, mint_authority_revoked=None, freeze_authority_revoked=None)
        self.assertIsNone(_pipeline()._rejection_reason(c, filters))

    def test_all_five_active_arms_enforce_fail_closed_security(self):
        configs = {
            "baseline": os.path.join(ROOT, "config", "params.json"),
            "sniper": os.path.join(ROOT, "config", "arms", "sniper.json"),
            "quality": os.path.join(ROOT, "config", "arms", "quality.json"),
            "entree_score": os.path.join(ROOT, "config", "arms", "entree_score.json"),
            "entree_hasard": os.path.join(ROOT, "config", "arms", "entree_hasard.json"),
        }
        p = _pipeline()
        for name, path in configs.items():
            with open(path, encoding="utf-8") as fh:
                filters = json.load(fh).get("filters", {})
            # Satisfy liquidity/volume/age/holders/concentration so only security gate is tested
            age = (
                float(filters.get("min_age_hours", 0.0))
                + float(filters.get("max_age_hours", 10.0))
            ) / 2.0
            base = _cand(
                liquidity_usd=500_000.0,
                initial_liquidity=100_000.0,
                volume_1h=200_000.0,
                age_hours=age,
                holders=500,
                smart_money_buys_30m=5,
                renowned_count=2,
                bluechip_owner_pct=2.0,
                swaps=1000,
                market_cap=500_000.0,
                history_highest_market_cap=520_000.0,
                volume_liquidity_ratio=2.0,
                price_change_1h=10.0,
                buys_5m=20,
                sells_5m=10,
                has_social=True,
                twitter_create_token_count=1,
                twitter_rename_count=0,
            )
            self.assertIsNone(p._rejection_reason(base, filters), name)
            rc_reason = p._rejection_reason(base.with_fields(rugcheck_score=None), filters)
            self.assertEqual(reason_family(rc_reason or ""), "rugcheck", name)
            mint_reason = p._rejection_reason(base.with_fields(mint_authority_revoked=None), filters)
            self.assertEqual(reason_family(mint_reason or ""), "authority", name)
            freeze_reason = p._rejection_reason(base.with_fields(freeze_authority_revoked=None), filters)
            self.assertEqual(reason_family(freeze_reason or ""), "authority", name)

    def test_failed_rugcheck_report_is_not_cached_for_15_minutes(self):
        tmp = tempfile.mkdtemp()
        params_path = os.path.join(tmp, "params.json")
        with open(params_path, "w", encoding="utf-8") as fh:
            json.dump({"filters": {"min_rugcheck_score": 70}}, fh)

        class FlakyRugCheck:
            def __init__(self):
                self.calls = 0

            def get_report(self, _addr):
                self.calls += 1
                return None

        class Disabled:
            enabled = False

        rc = FlakyRugCheck()
        pipe = ScanPipeline(
            params=ParamsStore(params_path),
            cache=TokenCache(os.path.join(tmp, "cache.json")),
            dex=Disabled(),
            helius=Disabled(),
            rugcheck=rc,
        )
        c = _cand(rugcheck_score=None)
        pipe._enrich_one(c, {})
        pipe._enrich_one(c, {})
        self.assertEqual(rc.calls, 2)


if __name__ == "__main__":
    unittest.main()
