from __future__ import annotations

from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "maintenance" / "audit_stock_daily_all_a.py"
FINALIZER = Path(__file__).resolve().parents[3] / "scripts" / "local" / "finalize_stock_daily_coverage.py"


def test_audit_is_read_only_exhaustive_and_preserves_eligibility() -> None:
    content = SCRIPT.read_text(encoding="utf-8").lower()
    assert "transaction isolation level repeatable read read only" in content
    assert "stock_suspension_history" in content
    assert "listed_date<=d.trade_date" in content
    # ref.stock.delisted_date is the first ineligible date. Including it creates
    # false gaps for every code whose source correctly has no bar on that day.
    assert "d.trade_date<u.delisted_date" in content
    assert "b.open is null" in content and "b.volume is null" in content
    assert "^(600|601|603|605|688)[0-9]{3}$" in content
    assert "^(000|001|002|003|300|301|302)[0-9]{3}$" in content
    assert "distinct on (market,code)" in content
    assert "distinct on (code)" not in content
    assert "market='bjse'" not in content
    assert "ref.stock_code_migration" not in content
    for forbidden in ("insert into", "update fact.", "delete from", "on conflict"):
        assert forbidden not in content


def test_local_coverage_finalizer_mutates_only_ordinary_shsz_a_shares() -> None:
    content = FINALIZER.read_text(encoding="utf-8")
    assert content.count("^(600|601|603|605|688)[0-9]{3}$") == 2
    assert content.count("^(000|001|002|003|300|301|302)[0-9]{3}$") == 2
    assert "stock.market in ('SHSE', 'SZSE', 'BJSE')" not in content
    assert "on conflict (market, code, trade_date) do nothing" in content
    assert "on conflict (code, trade_date) do nothing" not in content
    assert "calendar.trade_date < stock.delisted_date" in content
    assert "stock.delisted_date >= calendar.trade_date" not in content
