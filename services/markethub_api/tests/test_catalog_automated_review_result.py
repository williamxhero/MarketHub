from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

MIGRATION_ROOT = Path(__file__).resolve().parents[3] / "migrations" / "stock_catalog_authority_v2"
if str(MIGRATION_ROOT) not in sys.path:
    sys.path.insert(0, str(MIGRATION_ROOT))

import lifecycle_review  # noqa: E402


def test_automated_catalog_review_keeps_missing_market_evidence_as_no_go(tmp_path: Path) -> None:
    report = lifecycle_review._automated_report(
        date(2026, 11, 19),
        "0" * 64,
        {"markets": {}, "transfers_sha256": []},
        tmp_path,
    )

    assert report["decision"] == "no-go"
    assert report["structural_decision"] == "no-go"
    assert report["admission_decision"] == "no-go"
    assert report["production_admission"] is False
    assert {item["market"] for item in report["blockers"]} == {"SHSE", "SZSE"}
    assert len(report["admission_blockers"]) == 2

