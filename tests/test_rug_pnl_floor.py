import json
from types import SimpleNamespace

from src.core.journal import TradeJournal, correct_legacy_cost
from src.core.models import Candidate
from src.core.portfolio import PaperPortfolio
from src.core.positions import ExitAction, Position, apply_exit, cost_vs_entry

PARAMS = {
    "version": "2.0",
    "risk_per_trade": 0.03,
    "exit_rules": {
        "stop_loss_pct": -25,
        "take_profit_1": 100,
        "take_profit_2": 300,
        "take_profit_3": 500,
        "partial_sell_tp1_pct": 0.5,
        "partial_sell_tp2_pct": 0.5,
        "trailing_stop_activation": 200,
        "trailing_stop_distance_pct": 50,
        "max_hold_time_minutes": 240,
    },
    "filters": {},
    "scoring_weights": {},
    "learning": {},
}


def _candidate(price: float = 1.0) -> Candidate:
    return Candidate(
        token_address="mint_rug",
        symbol="RUG",
        name="Rug",
        chain="solana",
        price_usd=price,
        liquidity_usd=50_000.0,
        volume_1h=20_000.0,
    )


def _cost(total: float):
    return SimpleNamespace(
        total_cost_pct=total,
        partial=False,
        price_impact_pct=total,
        priority_fee_usd=0.0,
    )


def test_exit_cost_capped_at_100pct_of_sold():
    # going/up tp1_30 2026-11-04 : prix -68 %, devis 512 % -> perte <= mise
    entry, price = 0.0005025, 0.0001606
    cost = cost_vs_entry(512.205, price, entry)
    pnl = (price / entry - 1) * 100 - cost
    assert pnl >= -100.0 - 1e-9


def test_cost_vs_entry_zero_when_price_is_zero_and_clamps_negative():
    assert cost_vs_entry(50.0, 0.0, 1.0) == 0.0
    assert cost_vs_entry(-10.0, 1.0, 1.0) == 0.0


def test_normal_cost_unchanged():
    assert cost_vs_entry(3.0, 1.0, 1.0) == 3.0


def test_read_floor_on_absurd_row():
    row = {"cost_basis": "stake", "entry_price": 0.0005025, "pnl_pct": -231.74, "pnl_usd": -46.0846}
    out = correct_legacy_cost(dict(row))
    assert out["pnl_pct"] == -100.0
    assert out["pnl_pct_journal"] == -231.74
    assert abs(out["pnl_usd"] - (-46.0846 * 100 / 231.74)) < 1e-3


def test_read_floor_caps_buy_leg_entry_fee_row_at_minus_100():
    row = {
        "cost_basis": "stake",
        "entry_price": 1.0,
        "entry_cost_version": "buy-leg-v1",
        "entry_cost_pct": 3.0,
        "pnl_pct": -103.0,
        "pnl_usd": -103.0,
    }
    out = correct_legacy_cost(dict(row))
    assert out["pnl_pct"] == -100.0
    assert out["pnl_usd"] == -100.0
    assert out["pnl_floor_applied"] is True


def test_read_leaves_normal_row():
    row = {"cost_basis": "stake", "pnl_pct": -20.0, "pnl_usd": -5.0}
    assert correct_legacy_cost(dict(row))["pnl_pct"] == -20.0


def test_rug_pull_records_minus_100_even_with_stale_positive_price(tmp_path):
    calls = []
    journal = TradeJournal(str(tmp_path / "trades.jsonl"))
    portfolio = PaperPortfolio(
        capital=1000.0,
        journal=journal,
        positions_path=str(tmp_path / "open.json"),
        exit_fee_measurer=lambda tok, sz: calls.append((tok, sz)) or _cost(10.0),
    )
    pos = portfolio.open(_candidate(price=1.0), PARAMS, 100.0)
    calls.clear()

    # Stale price +126.6% when liquidity collapsed by -85% -> must record -100%, not +126.6%
    rows = portfolio.update(pos.id, price=2.266, liquidity_drop_pct=-85.0)
    assert len(rows) == 1
    row = rows[0]
    assert row["exit_reason"].startswith("RUG_PULL")
    assert row["exit_price"] == 0.0
    assert row["pnl_pct"] == -100.0
    assert row["pnl_usd"] == -100.0
    assert row["exit_cost_pct"] is None
    assert calls == []
    assert portfolio.capital == 900.0

    reloaded = PaperPortfolio(capital=1000.0, journal=journal)
    assert reloaded.capital == portfolio.capital


def test_rug_pull_after_partial_tp_loses_100pct_of_remaining_fraction_only(tmp_path):
    journal = TradeJournal(str(tmp_path / "trades.jsonl"))
    portfolio = PaperPortfolio(
        capital=1000.0,
        journal=journal,
        positions_path=str(tmp_path / "open.json"),
    )
    pos = portfolio.open(_candidate(price=1.0), PARAMS, 100.0)

    # TP1 sells 50% at +100% -> +50 USD realized
    tp_rows = portfolio.update(pos.id, price=2.0)
    assert len(tp_rows) == 1
    assert tp_rows[0]["pnl_usd"] == 50.0
    assert portfolio.positions[pos.id].remaining_fraction == 0.5

    # Remaining 50% exits on RUG_PULL despite stale observed price 0.16 (-84%)
    rug_rows = portfolio.update(pos.id, price=0.16, liquidity_drop_pct=-90.0)
    assert len(rug_rows) == 1
    assert rug_rows[0]["fraction_of_initial"] == 0.5
    assert rug_rows[0]["exit_price"] == 0.0
    assert rug_rows[0]["pnl_pct"] == -100.0
    assert rug_rows[0]["pnl_usd"] == -50.0

    aggregated = journal.read_positions()
    assert len(aggregated) == 1
    assert aggregated[0]["legs"] == 2
    assert aggregated[0]["pnl_usd"] == 0.0
    assert aggregated[0]["pnl_pct"] == 0.0
    assert aggregated[0]["final_leg_pnl_pct"] == -100.0
    assert portfolio.capital == 1000.0


def test_honeypot_force_close_records_minus_100(tmp_path):
    journal = TradeJournal(str(tmp_path / "trades.jsonl"))
    portfolio = PaperPortfolio(
        capital=1000.0,
        journal=journal,
        positions_path=str(tmp_path / "open.json"),
    )
    pos = portfolio.open(_candidate(price=1.0), PARAMS, 100.0)
    row = portfolio.force_close(pos.id, price=1.5, reason="HONEYPOT (unsellable)")
    assert row is not None
    assert row["exit_price"] == 0.0
    assert row["pnl_pct"] == -100.0
    assert row["pnl_usd"] == -100.0
    assert portfolio.capital == 900.0


def test_no_spot_long_leg_ever_records_below_minus_100(tmp_path):
    journal = TradeJournal(str(tmp_path / "trades.jsonl"))
    portfolio = PaperPortfolio(
        capital=1000.0,
        journal=journal,
        positions_path=str(tmp_path / "open.json"),
        exit_fee_measurer=lambda tok, sz: _cost(10.0),
    )
    pos = portfolio.open(_candidate(price=1.0), PARAMS, 100.0)

    # Near-zero price (-99.5%) + 5% entry fee + exit fee must still floor at -100.0%
    rows = portfolio.update(pos.id, price=0.005)
    assert len(rows) == 1
    assert rows[0]["pnl_pct"] == -100.0
    assert rows[0]["pnl_usd"] == -100.0

    # Raw JSONL line on disk must also be >= -100.0
    with open(journal.path, encoding="utf-8") as fh:
        raw = json.loads(fh.readline())
    assert raw["pnl_pct"] == -100.0

    reloaded = PaperPortfolio(capital=1000.0, journal=journal)
    assert reloaded.capital == portfolio.capital == 900.0


def test_apply_exit_enforces_rug_and_spot_long_floor():
    pos = Position(
        token_address="mint",
        symbol="TOK",
        chain="solana",
        entry_price=1.0,
        size_usd=100.0,
    )
    rugged = apply_exit(pos, ExitAction(1.0, "RUG_PULL (liquidité -80%)", is_final=True), price=2.5)
    assert rugged.realized_pnl_usd == -100.0

    floored = apply_exit(pos, ExitAction(1.0, "STOP_LOSS (-99%)", is_final=True), price=0.01, cost_pct=50.0)
    assert floored.realized_pnl_usd == -100.0
