from __future__ import annotations

import importlib.util
import hashlib
from pathlib import Path
import sys

import pytest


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
    assert "_read_published_manifest" in content
    assert '"url": f"/api/exports/{DATASET_ID}/{dataset_version}/files/{relative_path}"' in content
    assert "%s::date" in content
    assert "ensure_current_stock_daily_coverage" in content
    assert "mark_stock_daily_publication_online" in content
    assert "pg_try_advisory_lock" in content
    assert "Parquet publication lock timeout" in content
    assert "resuming stock daily Parquet publication" in content
    assert "retained resumable staging" in content
    assert "stock daily Parquet publication checkpoint" in content
    assert "part.mkdir(parents=True, exist_ok=True)" in content
    assert "_ordinary_a_share_sql" in content
    assert "STOCK_DAILY_SCOPE" in content
    assert "MARKETHUB_STOCK_DAILY_EXPORT_START" in content
    assert "_COVERAGE_STATE_SELECT_SQL" in content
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


def test_existing_manifest_must_match_current_market_version(tmp_path: Path) -> None:
    dataset_version = "mhd-v1-" + "a" * 64
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        '{"dataset_id":"stock_daily_1d","dataset_version":"'
        + dataset_version
        + '","market_data_version":"mhf-v1-'
        + "b" * 64
        + '"}',
        encoding="utf-8",
    )

    try:
        MODULE._read_published_manifest(manifest_path, dataset_version)
    except RuntimeError as exc:
        assert "published manifest identity mismatch" in str(exc)
    else:
        raise AssertionError("a manifest bound to another market version must be rejected")


def test_existing_frozen_publication_rechecks_source_identity(monkeypatch, tmp_path: Path) -> None:
    manifest = {
        "dataset_id": "stock_daily_1d",
        "dataset_version": "mhd-v1-" + "a" * 64,
        "market_scope": "wrong-scope",
        "partitions": [
            {
                "partition_key": "2024-01-01:2024-02-01",
                "status": "frozen",
                "start": "2024-01-01",
                "end_exclusive": "2024-02-01",
                    "source_identity_version": "markethub-stock-daily-source-v2",
                "rows": 1,
                "source_identity_version": "markethub-stock-daily-source-v3",
                "market_scope": "wrong-scope",
            }
        ],
    }
    from datetime import date

    with pytest.raises(RuntimeError, match="market scope differs"):
        MODULE._verify_existing_publication(None, tmp_path, manifest, date(2024, 1, 1), date(2024, 2, 10))


def test_months_preserve_partial_dataset_bounds() -> None:
    from datetime import date

    assert list(MODULE._months(date(2024, 1, 15), date(2024, 2, 10))) == [
        (date(2024, 1, 15), date(2024, 2, 1)),
        (date(2024, 2, 1), date(2024, 2, 11)),
    ]


def test_parquet_contract_reuses_precomputed_coverage_and_still_filters_fact_rows() -> None:
    assert "query_read_daily_state as materialized" in MODULE._COVERAGE_SQL
    assert "fact.stock_daily_1d" in MODULE._COVERAGE_SQL
    assert "coalesce(b.is_suspended,false) as is_suspended" in MODULE._BARS_SQL
    assert "stock_suspension_history suspension" in MODULE._COVERAGE_SQL


def test_partition_source_identity_excludes_ingestion_timestamp() -> None:
    row = {"code": "000001", "close": 10.0, "volume": 100, "loaded_at": "2026-09-28T00:00:00Z"}
    refreshed = {**row, "loaded_at": "2026-09-28T01:00:00Z"}

    assert MODULE._stable_source_row(row) == MODULE._stable_source_row(refreshed)
    assert "loaded_at" not in MODULE._stable_source_row(row)
    assert MODULE._stable_source_row(row)["volume"] == 100.0


def test_partition_identity_excludes_ingestion_timestamp() -> None:
    row = {"code": "000001", "volume": 100, "loaded_at": "2026-09-28T00:00:00Z"}

    assert MODULE._stable_source_row(row) == {"code": "000001", "volume": 100.0}
    assert "loaded_at" not in MODULE._stable_source_row(row)


def test_existing_legacy_publication_accepts_only_matching_legacy_identity(monkeypatch, tmp_path: Path) -> None:
    manifest = {
        "dataset_id": "stock_daily_1d",
        "dataset_version": "mhd-v1-" + "a" * 64,
        "market_scope": "wrong-scope",
        "partitions": [
            {
                "partition_key": "2024-01-01:2024-02-01",
                "status": "frozen",
                "start": "2024-01-01",
                "end_exclusive": "2024-02-01",
                "rows": 1,
                "source_identity_version": "legacy",
                "market_scope": "wrong-scope",
            }
        ],
    }
    from datetime import date

    with pytest.raises(RuntimeError, match="market scope differs"):
        MODULE._verify_existing_publication(None, tmp_path, manifest, date(2024, 1, 1), date(2024, 2, 10))


def test_parquet_coverage_uses_catalog_identity_for_bjse_migrations() -> None:
    assert "query_read_daily_state" in MODULE._COVERAGE_SQL
    assert "stock_code_migration" not in MODULE._COVERAGE_SQL


def test_failure_receipt_records_phase_and_resumable_staging(tmp_path: Path) -> None:
    import json

    staging = tmp_path / "staging"
    staging.mkdir()
    progress = {
        "phase": "partition",
        "dataset_version": "mhd-v1-" + "a" * 64,
        "market_version": "mhf-v1-" + "b" * 64,
        "staging": str(staging),
    }
    error = MODULE.psycopg.errors.QueryCanceled("private SQL text")
    receipt_path = MODULE._write_publish_failure_receipt(progress, error, MODULE.time.monotonic())
    assert receipt_path == staging / "publisher-failure.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["phase"] == "partition"
    assert receipt["reason"] == "query_canceled"
    assert receipt["resumable"] is True
    assert receipt["dataset_version"] == progress["dataset_version"]
    assert "private SQL" not in receipt_path.read_text(encoding="utf-8")


def test_receipt_io_failure_preserves_publish_error(tmp_path, monkeypatch, caplog):
    from contextlib import nullcontext
    import json

    error = MODULE.psycopg.errors.QueryCanceled("statement timeout private SQL")

    def fail(*args, progress, **kwargs):
        progress.update(phase="partition", staging=str(tmp_path))
        raise error

    def unavailable(*args):
        raise OSError("private storage details")

    monkeypatch.setattr(MODULE, "_publication_lock", nullcontext)
    monkeypatch.setattr(MODULE, "_publish_locked", fail)
    monkeypatch.setattr(MODULE.os, "replace", unavailable)
    with pytest.raises(MODULE.psycopg.errors.QueryCanceled) as raised:
        MODULE.publish(tmp_path, "zstd", 1)
    assert raised.value is error
    diagnostic = json.loads(caplog.messages[-1].split(" ", 1)[1])
    assert diagnostic["reason"] == "statement_timeout"
    assert diagnostic["failure_receipt"] == ""
    assert diagnostic["receipt_error_type"] == "OSError"
    assert "private" not in caplog.text
    assert not list(tmp_path.iterdir())


def test_failure_receipt_is_omitted_after_final_manifest(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "manifest.json").write_text("{}", encoding="utf-8")
    result = MODULE._write_publish_failure_receipt(
        {"staging": str(staging), "phase": "promote"},
        RuntimeError("failed"),
        MODULE.time.monotonic(),
    )
    assert result is None

@pytest.mark.parametrize("bad", ["nan", "inf", "-1", "3601"])
def test_lock_wait_must_be_bounded(monkeypatch, bad):
    monkeypatch.setenv("MARKETHUB_PARQUET_PUBLISH_LOCK_TIMEOUT_SECONDS", bad)
    with pytest.raises(ValueError):
        MODULE._publish_lock_timeout_seconds()


@pytest.mark.parametrize("message,reason", [
    ("canceling statement due to statement timeout", "statement_timeout"),
    ("canceling statement due to user request", "query_canceled"),
])
def test_coverage_failure_diagnostic_preserves_exception(monkeypatch, caplog, tmp_path, message, reason):
    import json
    from contextlib import nullcontext
    from datetime import date

    error = MODULE.psycopg.errors.QueryCanceled(message + " private query details")

    def fail():
        raise error

    monkeypatch.setattr(MODULE, "_publication_lock", nullcontext)
    monkeypatch.setattr(MODULE, "ensure_current_stock_daily_coverage", fail)
    with pytest.raises(MODULE.psycopg.errors.QueryCanceled) as raised:
        MODULE.publish(tmp_path, "zstd", 1, start=date(2026, 10, 16))
    assert raised.value is error
    receipt = json.loads(caplog.messages[-1].split(" ", 1)[1])
    assert receipt["phase"] == "coverage" and receipt["reason"] == reason
    assert receipt["full"] is False and receipt["elapsed_seconds"] >= 0
    assert "private" not in caplog.text
    assert not list(tmp_path.iterdir())


def test_rebind_validates_real_parquet_receipt_types_and_sizes(tmp_path, monkeypatch):
    from datetime import date
    from copy import deepcopy

    start, end = date(2026, 10, 16), date(2026, 10, 17)
    part = tmp_path / "year=2026" / "month=10"
    part.mkdir(parents=True)
    files, hashes = [], []
    for name, schema, fields in [
        ("bars", MODULE.BARS_SCHEMA, {"trade_date": start, "close": 10.0}),
        ("coverage", MODULE.COVERAGE_SCHEMA, {"expected_rows": 1, "actual_rows": 1,
         "missing_rows": 0, "missing_trade_dates": [], "complete": True}),
    ]:
        path = part / f"{name}.parquet"
        table = MODULE.pa.Table.from_pylist([dict(market="SZSE", code="000001", **fields)], schema=schema)
        MODULE.pq.write_table(table, path)
        files.append(MODULE._file_record(tmp_path, path, 1, "version"))
        rows = table.to_pylist()
        hashes.append(MODULE.canonical_records_sha256(
            [MODULE._stable_source_row(rows[0])] if name == "bars" else rows))
    monkeypatch.setattr(MODULE, "_bars_identity", lambda *_: (1, hashes[0]))
    monkeypatch.setattr(MODULE, "_coverage_identity", lambda *_: ([], 1, hashes[1]))
    partition = dict(start=str(start), end_exclusive=str(end), partition_key=MODULE.partition_key(start, end),
                     schema_version=MODULE.PARTITION_SCHEMA_VERSION, status="frozen", rows=1, files=files,
                     market_scope=MODULE.STOCK_DAILY_SCOPE, source_sha256=hashes[0], coverage_sha256=hashes[1],
                     source_identity_version=MODULE.PARTITION_SOURCE_IDENTITY_VERSION)
    manifest = dict(market_scope=MODULE.STOCK_DAILY_SCOPE, files=files, partitions=[partition],
                    range={"start": str(start), "end": str(start)})
    MODULE._verify_existing_publication(None, tmp_path, manifest, start, start)
    for field, value in [("bytes", 0), ("rows", True), ("rows", "1")]:
        bad = deepcopy(manifest)
        bad["files"][1][field] = value
        with pytest.raises(RuntimeError, match="file changed|row count"):
            MODULE._verify_existing_publication(None, tmp_path, bad, start, start)

@pytest.mark.parametrize("partitions", [None, {}, [None], [{"source_identity_version": "bad"}]])
def test_published_manifest_malformed_partitions_fail_closed(tmp_path: Path, partitions) -> None:
    import json
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"dataset_id": MODULE.DATASET_ID, "dataset_version": "v", "partitions": partitions}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="published manifest identity mismatch"):
        MODULE._read_published_manifest(path, "v")


@pytest.mark.parametrize("extra", ["year=2026/month=09/bars.parquet", "extra.parquet",
                                   "year=2026/month=10/extra.parquet", "manifest.json"])
def test_resume_skips_unlisted_staging_without_modifying_it(tmp_path, extra):
    from datetime import date

    day = date(2026, 10, 16)
    stale = tmp_path / "version-full-old"
    artifact = stale / extra
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"keep")
    root, completed = MODULE._resume_staging(tmp_path, "version", day, day, set(), "full")
    assert root != stale and completed == {} and artifact.read_bytes() == b"keep"


def test_complete_staging_requires_both_files_across_year_boundary(tmp_path):
    from datetime import date

    first, last = date(2025, 12, 31), date(2026, 1, 2)
    for year, month in [(2025, 12), (2026, 1)]:
        part = tmp_path / f"year={year}" / f"month={month:02d}"
        part.mkdir(parents=True)
        for name in ("bars.parquet", "coverage.parquet"):
            (part / name).touch()
    MODULE._check_staging_layout(tmp_path, first, last, complete=True)
    (part / "coverage.parquet").unlink()
    with pytest.raises(RuntimeError, match="do not cover"):
        MODULE._check_staging_layout(tmp_path, first, last, complete=True)


@pytest.mark.parametrize("changed", [False, True])
def test_bounded_resume_promotes_only_indexed_files_and_preserves_failure(tmp_path, monkeypatch, changed):
    from datetime import date
    from unittest.mock import MagicMock

    day = date(2026, 10, 16)
    parent = tmp_path / MODULE.DATASET_ID / ".staging"
    staging = parent / f"dataset-bounded-{day}_{day}-market-previous"
    part = staging / "year=2026" / "month=10"
    part.mkdir(parents=True)
    (staging / "publisher-failure.json").write_bytes(b"prior evidence")
    files, hashes = [], []
    for name, schema, fields in [
        ("bars", MODULE.BARS_SCHEMA, {"trade_date": day, "close": 10.0}),
        ("coverage", MODULE.COVERAGE_SCHEMA, {"expected_rows": 1, "actual_rows": 1,
         "missing_rows": 0, "missing_trade_dates": [], "complete": True}),
    ]:
        path = part / f"{name}.parquet"
        table = MODULE.pa.Table.from_pylist([dict(market="SZSE", code="000001", **fields)], schema=schema)
        MODULE.pq.write_table(table, path)
        files.append(MODULE._file_record(staging, path, 1, "dataset"))
        rows = table.to_pylist()
        hashes.append(MODULE.canonical_records_sha256(
            [MODULE._stable_source_row(rows[0])] if name == "bars" else rows))
    (part / "checkpoint.json").write_text(MODULE.json.dumps({
        "market_scope": MODULE.STOCK_DAILY_SCOPE,
        "partition_key": MODULE.partition_key(day, day + date.resolution),
        "source_identity_version": MODULE.PARTITION_SOURCE_IDENTITY_VERSION,
        "files": [item["sha256"] for item in files],
        "source_sha256": hashes[0], "coverage_sha256": hashes[1],
    }), encoding="utf8")
    old = tmp_path / "previous-bars.parquet"
    old.hardlink_to(part / "bars.parquet")
    original = old.read_bytes()
    current = MODULE.pq.ParquetFile(old).read().to_pylist()
    if changed:
        current[0]["close"] = 11.0
    current_hash = MODULE.canonical_records_sha256([MODULE._stable_source_row(current[0])])
    connect = MagicMock()
    snapshot = connect.return_value.__enter__.return_value
    snapshot.cursor.return_value.__enter__.return_value.fetchmany.side_effect = [current, []]
    monkeypatch.setattr(MODULE, "_connect", connect)
    monkeypatch.setattr(MODULE, "_dataset_state", lambda _: ("base", 1, "dataset"))
    monkeypatch.setattr(MODULE, "_market_version", lambda _: "market")
    monkeypatch.setattr(MODULE, "_publication_bounds", lambda _: {"first": day, "last": day})
    monkeypatch.setattr(MODULE, "_verify_reviewed_days", lambda _: set())
    monkeypatch.setattr(MODULE, "_bars_identity", lambda *_: (1, current_hash))
    monkeypatch.setattr(MODULE, "_coverage_identity", lambda *_: (rows, 1, hashes[1]))
    monkeypatch.setattr(MODULE, "ensure_current_stock_daily_coverage",
                        lambda: {"complete": True, "dataset_version": "dataset"})
    monkeypatch.setattr(MODULE, "_record_mapping", lambda *_: pytest.fail("bounded mapping"))
    progress = {}
    manifest = MODULE._publish_locked(tmp_path, "zstd", 1024, start=day, end=day, progress=progress)
    assert progress["resumed_months"] == 1
    assert manifest["publication_stats"]["partitions_built"] == int(changed)
    assert manifest["partitions"][0]["action"] == ("build" if changed else "resume_staging")
    root = tmp_path / manifest["relative_root"]
    assert old.read_bytes() == original
    assert MODULE.pq.ParquetFile(root / files[0]["path"]).read().to_pylist() == current
    assert {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} == {
        "manifest.json", *(item["path"] for item in files)}
    archived, = parent.glob("failure-*/publisher-failure.json")
    assert archived.read_bytes() == b"prior evidence"
    assert not staging.exists()



@pytest.mark.parametrize("other", ["year=2026/month=09/coverage.parquet",
                                   "year=2026/month=10/bars.parquet", None])
def test_reuse_requires_two_distinct_files_from_requested_month(other):
    from datetime import date

    files = [{"path": "year=2026/month=10/bars.parquet"}, {"path": other}]
    with pytest.raises(RuntimeError, match="expected Parquet files"):
        MODULE._require_partition_files(files, date(2026, 10, 16))
