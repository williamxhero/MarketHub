from __future__ import annotations

import importlib.util
import hashlib
import json
from pathlib import Path
from datetime import date
import sys


SCRIPT = (
    Path(__file__).resolve().parents[3] / "scripts" / "publisher" / "publish_stock_daily_parquet.py"
)
DAILY_COVERAGE_READ_MODEL = (
    Path(__file__).resolve().parents[1] / "src" / "services" / "daily_coverage_read_model.py"
)
SPEC = importlib.util.spec_from_file_location("publish_stock_daily_parquet", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)

BACKFILL_CONTRACTS = (
    Path(__file__).resolve().parents[3] / "scripts" / "maintenance" / "backfill_contracts.py"
)
BACKFILL_SPEC = importlib.util.spec_from_file_location("backfill_contracts_scope", BACKFILL_CONTRACTS)
assert BACKFILL_SPEC is not None and BACKFILL_SPEC.loader is not None
BACKFILL_MODULE = importlib.util.module_from_spec(BACKFILL_SPEC)
sys.modules[BACKFILL_SPEC.name] = BACKFILL_MODULE
BACKFILL_SPEC.loader.exec_module(BACKFILL_MODULE)
sys.path.insert(0, str(BACKFILL_CONTRACTS.parent))
PRICE_BAND_CONTRACTS = Path(__file__).resolve().parents[3] / "scripts" / "maintenance" / "backfill_stock_price_band.py"
PRICE_BAND_SPEC = importlib.util.spec_from_file_location("backfill_stock_price_band_scope", PRICE_BAND_CONTRACTS)
assert PRICE_BAND_SPEC is not None and PRICE_BAND_SPEC.loader is not None
PRICE_BAND_MODULE = importlib.util.module_from_spec(PRICE_BAND_SPEC)
sys.modules[PRICE_BAND_SPEC.name] = PRICE_BAND_MODULE
PRICE_BAND_SPEC.loader.exec_module(PRICE_BAND_MODULE)


def test_publisher_contract_is_immutable_streaming_and_fail_closed() -> None:
    content = SCRIPT.read_text(encoding="utf-8")

    assert MODULE.DATASET_ID == "stock_daily_1d"
    assert MODULE.SCHEMA_VERSION == "markethub-stock-daily-parquet-v1"
    assert "fetchmany(row_group_rows)" in content
    assert "coverage incomplete" in content
    assert "changed during publish" in content
    assert "os.replace(staging, final_root)" in content
    assert "market version mapping conflict" in content
    assert "published manifest identity mismatch" in content
    assert "_rebind_existing_manifest" in content
    assert "_read_published_manifest" in content
    assert '"url": f"/api/exports/{DATASET_ID}/{dataset_version}/files/{relative_path}"' in content
    assert "ensure_current_stock_daily_coverage" in content
    assert "mark_stock_daily_publication_online" in content
    assert "pg_try_advisory_lock" in content
    assert "Parquet publication lock timeout" in content
    assert "resuming stock daily Parquet publication" in content
    assert "retained resumable staging" in content
    assert "stock daily Parquet publication checkpoint" in content
    assert "part.mkdir(parents=True, exist_ok=True)" in content
    assert "MARKETHUB_STOCK_DAILY_EXPORT_START" in content
    assert "d.trade_date<u.delisted_date" in content
    assert tuple(field.name for field in MODULE.BARS_SCHEMA) == (
        "market",
        "code",
        "trade_date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "is_suspended",
        "is_st",
        "pre_close",
        "change",
        "pct_chg",
        "adj_factor",
        "loaded_at",
    )


def test_publisher_only_promotes_complete_coverage_to_online() -> None:
    content = DAILY_COVERAGE_READ_MODEL.read_text(encoding="utf-8")

    assert "def mark_stock_daily_publication_online" in content
    assert "set status='online'" in content
    assert "where dataset_id=%s and dataset_version=%s and coverage_ready and complete" in content
    assert "mark_stock_daily_publication_ready = mark_stock_daily_publication_online" in content


def test_dataset_version_matches_api_contract() -> None:
    first = MODULE._version("stock_daily_1d", "baseline", 4)
    second = MODULE._version("stock_daily_1d", "baseline", 5)
    assert first.startswith("mhd-v1-") and len(first) == 71
    assert first != second


def test_publisher_rejects_market_version_drift_during_stable_dataset_publish() -> None:
    try:
        MODULE._require_version_unchanged(
            "market data version",
            "mhf-v1-" + "a" * 64,
            "mhf-v1-" + "b" * 64,
        )
    except RuntimeError as exc:
        assert str(exc) == (
            "market data version changed during publish: "
            "start=mhf-v1-" + "a" * 64 + " end=mhf-v1-" + "b" * 64
        )
    else:
        raise AssertionError("market version drift must fail closed")


def test_publisher_accepts_unchanged_market_version() -> None:
    version = "mhf-v1-" + "a" * 64
    MODULE._require_version_unchanged("market data version", version, version)


def test_publisher_uses_the_canonical_health_market_version(monkeypatch) -> None:
    version = "mhf-v1-" + "c" * 64
    monkeypatch.setattr(MODULE, "current_market_data_version", lambda: version)
    assert MODULE._market_version() == version


def test_existing_manifest_can_be_rebound_after_dataset_identity_validation(tmp_path: Path) -> None:
    dataset_version = "mhd-v1-" + "a" * 64
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({
        "dataset_id": "stock_daily_1d",
        "dataset_version": dataset_version,
        "market_data_version": "mhf-v1-" + "b" * 64,
        "market_scope": "SHSE,SZSE",
        "partitions": [{"market_scope": "SHSE,SZSE"}],
    }), encoding="utf-8")

    manifest = MODULE._read_published_manifest(manifest_path, dataset_version)
    assert manifest["market_data_version"] == "mhf-v1-" + "b" * 64
    rebound = MODULE._rebind_existing_manifest(tmp_path, manifest, "mhf-v1-" + "c" * 64)
    assert rebound["market_data_version"] == "mhf-v1-" + "c" * 64
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["market_data_version"] == rebound["market_data_version"]


def test_existing_frozen_publication_rechecks_source_identity(monkeypatch, tmp_path: Path) -> None:
    content = b"immutable bars"
    bars = tmp_path / "year=2024" / "month=01" / "bars.parquet"
    bars.parent.mkdir(parents=True)
    bars.write_bytes(content)
    coverage_content = b"coverage"
    coverage_file = bars.parent / "coverage.parquet"
    coverage_file.write_bytes(coverage_content)
    manifest = {
        "dataset_id": "stock_daily_1d",
        "dataset_version": "mhd-v1-" + "a" * 64,
        "market_scope": "SHSE,SZSE",
        "range": {"start": "2024-01-01", "end": "2024-01-31"},
        "partitions": [
            {
                "partition_key": "2024-01-01:2024-02-01",
                "market_scope": "SHSE,SZSE",
                "status": "frozen",
                "start": "2024-01-01",
                "end_exclusive": "2024-02-01",
                    "source_identity_version": "markethub-stock-daily-source-v2",
                "rows": 1,
                "source_sha256": "source",
                "coverage_sha256": "coverage",
                "files": [
                    {
                        "path": "year=2024/month=01/bars.parquet",
                        "sha256": hashlib.sha256(content).hexdigest(),
                        "bytes": len(content),
                    },
                    {
                        "path": "year=2024/month=01/coverage.parquet",
                        "sha256": hashlib.sha256(coverage_content).hexdigest(),
                        "bytes": len(coverage_content),
                    }
                ],
            }
        ],
    }
    partition_files = [
        MODULE._file_record(tmp_path, bars, 1, manifest["dataset_version"]),
        MODULE._file_record(tmp_path, coverage_file, 1, manifest["dataset_version"]),
    ]
    manifest["partitions"][0]["files"] = partition_files
    manifest["files"] = partition_files
    monkeypatch.setattr(MODULE, "_bars_identity", lambda *_: (1, "source"))
    monkeypatch.setattr(MODULE, "_coverage_identity", lambda *_: ([], 1, "coverage"))
    MODULE._verify_existing_publication(None, tmp_path, manifest, date(2024, 1, 1), date(2024, 1, 31))

    monkeypatch.setattr(MODULE, "_bars_identity", lambda *_: (1, "changed"))
    try:
        MODULE._verify_existing_publication(None, tmp_path, manifest, date(2024, 1, 1), date(2024, 1, 31))
    except RuntimeError as exc:
        assert "content identity changed" in str(exc)
    else:
        raise AssertionError("changed frozen source identity must fail closed")


def test_months_preserve_partial_dataset_bounds() -> None:
    from datetime import date

    assert list(MODULE._months(date(2024, 1, 15), date(2024, 2, 10))) == [
        (date(2024, 1, 15), date(2024, 2, 1)),
        (date(2024, 2, 1), date(2024, 2, 11)),
    ]


def test_parquet_contract_reuses_precomputed_coverage_and_still_filters_fact_rows() -> None:
    assert "fact.stock_daily_1d" not in MODULE._COVERAGE_SQL
    assert "0::int as missing_rows" in MODULE._COVERAGE_SQL
    assert "coalesce(b.is_suspended,false)=true" in MODULE._BARS_SQL
    assert "stock_suspension_history x" in MODULE._BARS_SQL


def test_partition_source_identity_excludes_ingestion_timestamp() -> None:
    row = {"code": "000001", "close": 10.0, "volume": 100, "loaded_at": "2026-09-28T00:00:00Z"}
    refreshed = {**row, "loaded_at": "2026-09-28T01:00:00Z"}

    assert MODULE._stable_source_row(row) == MODULE._stable_source_row(refreshed)
    assert "loaded_at" not in MODULE._stable_source_row(row)
    assert MODULE._stable_source_row(row)["volume"] == 100.0


def test_legacy_partition_identity_is_available_only_for_migration() -> None:
    row = {"code": "000001", "volume": 100, "loaded_at": "2026-09-28T00:00:00Z"}

    assert MODULE._legacy_source_row(row) == row
    assert MODULE._stable_source_row(row) != MODULE._legacy_source_row(row)


def test_existing_legacy_publication_accepts_only_matching_legacy_identity(monkeypatch, tmp_path: Path) -> None:
    content = b"immutable bars"
    bars = tmp_path / "year=2024" / "month=01" / "bars.parquet"
    bars.parent.mkdir(parents=True)
    bars.write_bytes(content)
    coverage_content = b"coverage"
    coverage_file = bars.parent / "coverage.parquet"
    coverage_file.write_bytes(coverage_content)
    manifest = {
        "dataset_id": "stock_daily_1d",
        "dataset_version": "mhd-v1-" + "a" * 64,
        "market_scope": "SHSE,SZSE",
        "range": {"start": "2024-01-01", "end": "2024-01-31"},
        "partitions": [
            {
                "partition_key": "2024-01-01:2024-02-01",
                "market_scope": "SHSE,SZSE",
                "status": "frozen",
                "start": "2024-01-01",
                "end_exclusive": "2024-02-01",
                "rows": 1,
                "source_sha256": "legacy",
                "coverage_sha256": "coverage",
                "files": [{
                    "path": "year=2024/month=01/bars.parquet",
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "bytes": len(content),
                }, {
                    "path": "year=2024/month=01/coverage.parquet",
                    "sha256": hashlib.sha256(coverage_content).hexdigest(),
                    "bytes": len(coverage_content),
                }],
            }
        ],
    }
    partition_files = [
        MODULE._file_record(tmp_path, bars, 1, manifest["dataset_version"]),
        MODULE._file_record(tmp_path, coverage_file, 1, manifest["dataset_version"]),
    ]
    manifest["partitions"][0]["files"] = partition_files
    manifest["files"] = partition_files
    monkeypatch.setattr(MODULE, "_bars_identity", lambda *_: (1, "stable"))
    monkeypatch.setattr(MODULE, "_legacy_bars_identity", lambda *_: (1, "legacy"))
    monkeypatch.setattr(MODULE, "_coverage_identity", lambda *_: ([], 1, "coverage"))
    MODULE._verify_existing_publication(None, tmp_path, manifest, date(2024, 1, 1), date(2024, 1, 31))

    monkeypatch.setattr(MODULE, "_legacy_bars_identity", lambda *_: (1, "changed"))
    try:
        MODULE._verify_existing_publication(None, tmp_path, manifest, date(2024, 1, 1), date(2024, 1, 31))
    except RuntimeError as exc:
        assert "content identity changed" in str(exc)
    else:
        raise AssertionError("legacy identity migration must fail closed when the legacy hash changes")


def test_daily_publication_excludes_b_shares_from_normal_and_reviewed_scope() -> None:
    shanghai_ordinary = "^(600|601|603|605|688)[0-9]{3}$"
    shenzhen_ordinary = "^(000|001|002|003|300|301|302)[0-9]{3}$"

    assert f"stock.code ~ '{shanghai_ordinary}'" in MODULE._COVERAGE_SQL
    assert f"stock.code ~ '{shenzhen_ordinary}'" in MODULE._COVERAGE_SQL
    assert f"code ~ '{shanghai_ordinary}'" in MODULE._COVERAGE_SQL
    assert f"code ~ '{shenzhen_ordinary}'" in MODULE._COVERAGE_SQL
    assert f"b.code ~ '{shanghai_ordinary}'" in MODULE._BARS_SQL
    assert f"b.code ~ '{shenzhen_ordinary}'" in MODULE._BARS_SQL
    assert "left(code,1)='6'" not in MODULE._COVERAGE_SQL
    assert "left(b.code,1)='6'" not in MODULE._BARS_SQL


def test_financial_backfill_target_sql_selects_only_ordinary_a_shares() -> None:
    captured: dict[str, str] = {}
    rows = [
        {"market": "SHSE", "code": str(600000 + index), "matches_reviewed_scope": True}
        for index in range(1000)
    ]

    def read_rows(statement: str, _params: tuple[str]) -> list[dict[str, object]]:
        captured["statement"] = statement
        return rows

    assert len(BACKFILL_MODULE.active_stock_universe("2026-12-16", read_rows=read_rows)) == 1000
    assert captured["statement"].count("^(600|601|603|605|688)[0-9]{3}$") >= 3
    assert captured["statement"].count("^(000|001|002|003|300|301|302)[0-9]{3}$") >= 3
    assert BACKFILL_MODULE.REVIEWED_ORDINARY_A_SHARE_FILTER in captured["statement"]


def test_financial_backfill_rejects_b_share_rows_fail_closed() -> None:
    rows = [
        {"market": "SHSE", "code": str(600000 + index), "matches_reviewed_scope": True}
        for index in range(1000)
    ]
    rows.extend([
        {"market": "SHSE", "code": "900901", "matches_reviewed_scope": True},
        {"market": "SZSE", "code": "200002", "matches_reviewed_scope": True},
    ])

    try:
        BACKFILL_MODULE.active_stock_universe("2026-12-16", read_rows=lambda *_: rows)
    except RuntimeError as exc:
        assert "普通A股" in str(exc)
    else:
        raise AssertionError("B-share targets must fail closed")


def test_dated_fact_scope_filters_stored_legacy_rows_by_ordinary_a_share_identity() -> None:
    source = __import__("inspect").getsource(BACKFILL_MODULE.require_dated_financial_fact_scope)
    assert "sql.SQL(STORED_ORDINARY_A_SHARE_FILTER)" in source
    assert "where ({}) and not exists (" in source
    assert "stored.market = 'SHSE'" in BACKFILL_MODULE.STORED_ORDINARY_A_SHARE_FILTER
    assert "stored.code ~ '^(600|601|603|605|688)[0-9]{3}$'" in BACKFILL_MODULE.STORED_ORDINARY_A_SHARE_FILTER
    assert "stored.market = 'SZSE'" in BACKFILL_MODULE.STORED_ORDINARY_A_SHARE_FILTER
    assert "stored.code ~ '^(000|001|002|003|300|301|302)[0-9]{3}$'" in BACKFILL_MODULE.STORED_ORDINARY_A_SHARE_FILTER


def test_historical_price_band_receipt_projection_keeps_only_ordinary_a_shares() -> None:
    rows = [
        {"market": "SHSE", "code": "600000"},
        {"market": "SHSE", "code": "900901"},
        {"market": "SZSE", "code": "000001"},
        {"market": "SZSE", "code": "200002"},
        {"market": "HKEX", "code": "00700"},
        {"market": "BJSE", "code": "920001"},
    ]

    projected = PRICE_BAND_MODULE._reviewed_rows(rows)

    assert [(row["market"], row["code"]) for row in projected] == [
        ("SHSE", "600000"),
        ("SZSE", "000001"),
    ]


def test_current_backfill_callers_do_not_use_beijing_only_scope() -> None:
    maintenance = Path(__file__).resolve().parents[3] / "scripts" / "maintenance"
    for filename in ("run_stock_backfill_pair.py", "atomic_stock_finance.py", "backfill_stock_price_band.py"):
        source = (maintenance / filename).read_text(encoding="utf-8")
        assert "EXCLUDE_BEIJING_SQL" not in source
        assert "ORDINARY_A_SHARE_FILTER" in source
    pair = (maintenance / "run_stock_backfill_pair.py").read_text(encoding="utf-8")
    atomic = (maintenance / "atomic_stock_finance.py").read_text(encoding="utf-8")
    assert "and ({})" in pair
    assert "and ({})" in atomic
    for filename in ("backfill_stock_money_flow.py", "backfill_stock_market_indicators.py"):
        source = (maintenance / filename).read_text(encoding="utf-8")
        assert "and ({ORDINARY_A_SHARE_FILTER})" in source
