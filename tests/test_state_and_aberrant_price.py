"""Tests de non-régression pour les correctifs du 21/12/2026 :
1. Écriture d'état / live_mode_allowed quand baseline a learning=false (self.learning is None).
2. Garde-fou contre les prix de sortie aberrants (glitch Warren du 02/12).
"""

import math
from types import SimpleNamespace

from src.core.journal import TradeJournal
from src.core.models import Candidate
from src.core.portfolio import PaperPortfolio
from src.core.positions import Position, is_aberrant_price
from src.main import AlphaLoop


def _candidate(price: float = 0.05) -> Candidate:
    return Candidate(
        token_address="F48FcVZSX7yj17mN8ig4GQKY6gM4QK3gzRgxTrTegam4",
        symbol="WARREN", name="Warren",
        chain="solana",
        price_usd=price,
        liquidity_usd=150_000.0,
        volume_1h=90_000.0,
        age_hours=6.0,
        holders=1000,
        rugcheck_score=99.0,
        alpha_score=65.0,
    )


def test_live_mode_allowed_when_learning_disabled():
    loop = AlphaLoop.__new__(AlphaLoop)
    loop.learning = None
    allowed, reason = loop._live_mode_allowed()
    assert allowed is False
    assert "apprentissage" in reason.lower()


def test_live_mode_allowed_delegates_when_learning_present():
    loop = AlphaLoop.__new__(AlphaLoop)
    loop.learning = SimpleNamespace(live_mode_allowed=lambda: (True, "ok"))
    assert loop._live_mode_allowed() == (True, "ok")


def test_is_aberrant_price_rejects_non_finite_and_extreme_jumps():
    pos = Position(
        token_address="tok",
        symbol="WARREN",
        chain="solana",
        entry_price=0.02583,
        size_usd=5.0,
    )
    # Cas réel Warren (02/12) : 0.02583 -> 561.64 (x21 743)
    assert is_aberrant_price(pos, 561.64) is True
    assert is_aberrant_price(pos, math.nan) is True
    assert is_aberrant_price(pos, math.inf) is True
    assert is_aberrant_price(pos, 0.0) is True
    assert is_aberrant_price(pos, -1.0) is True

    # Prix plausibles : x1, x5, x50 acceptés
    assert is_aberrant_price(pos, 0.02583) is False
    assert is_aberrant_price(pos, 0.02583 * 5) is False
    assert is_aberrant_price(pos, 0.02583 * 50) is False
    # Au-delà de x100 en un seul saut : rejeté
    assert is_aberrant_price(pos, 0.02583 * 101) is True


def test_portfolio_update_ignores_aberrant_exit_price(tmp_path):
    journal = TradeJournal(str(tmp_path / "trades_log.jsonl"))
    portfolio = PaperPortfolio(
        capital=500.0,
        journal=journal,
        positions_path=str(tmp_path / "open_positions.json"),
    )
    pos = portfolio.open(_candidate(price=0.09021), size_usd=4.0, params={})
    assert pos is not None

    # Glitch prix x6 295 : ignoré, position toujours ouverte, aucun trade journalisé
    rows = portfolio.update(pos.id, price=567.89)
    assert rows == []
    assert pos.id in portfolio.positions
    assert portfolio.positions[pos.id].is_open is True
    assert portfolio.positions[pos.id].high_water_pct == 0.0
    assert journal.read_all() == []

    # Un prix normal ensuite continue de fonctionner (ex. TP3 à +500%)
    rows_ok = portfolio.update(pos.id, price=0.09021 * 6.5)
    assert len(rows_ok) == 1
    assert "TAKE_PROFIT_3" in rows_ok[0]["exit_reason"]
