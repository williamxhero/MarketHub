"""Export one committed recovery day as immutable, versioned Parquet files."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date
from hashlib import file_digest, sha256
from ipaddress import ip_address
import importlib
import json
import os
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType

import psycopg
from psycopg.rows import dict_row, tuple_row
import pyarrow as pa
import pyarrow.parquet as pq

from quotemux.infra.db import config
from services.daily_coverage_read_model import _dataset_state, inspect_stock_daily_day


FORMAT = "markethub-reviewed-stock-day-v1"
ORDINARY_FORMAT = "markethub-reviewed-ordinary-stock-day-v2"
FOLDER = "stock_daily_recovery"
KEY_FIELDS = (("market", pa.string()), ("code", pa.string()), ("trade_date", pa.date32()))
DAILY_FIELDS = {
    "open": pa.float64(), "high": pa.float64(), "low": pa.float64(), "close": pa.float64(),
    "volume": pa.float64(), "amount": pa.float64(), "is_suspended": pa.bool_(), "is_st": pa.bool_(),
    "pre_close": pa.float64(), "change": pa.float64(), "pct_chg": pa.float64(), "adj_factor": pa.float64(),
}
BAND_FIELDS = {
    "upper_limit": pa.float64(), "lower_limit": pa.float64(),
    "price_band_status": pa.string(), "source_evidence_sha256": pa.string(), "source": pa.string(),
}
SHA256 = re.compile(r"[a-f0-9]{64}")
recovery_preflight: ModuleType | None = None
recovery_writer: ModuleType | None = None
lifecycle_review_module: ModuleType | None = None
runtime_member_sha256: dict[str, str] = {}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def encode(document: dict) -> bytes:
    return (json.dumps(document, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
                       allow_nan=False) + "\n").encode("utf-8")


def inspect_dated_catalog(connection, day: date, pin: str, facts_review: dict) -> dict:
    require(lifecycle_review_module is not None, "the pinned lifecycle reviewer has not been loaded")
    CUTOFF_ID = lifecycle_review_module.CUTOFF_ID
    _canonical_sha256 = lifecycle_review_module._canonical_sha256
    dated_catalog_identity = lifecycle_review_module.dated_catalog_identity
    validate_ordinary_facts = lifecycle_review_module.validate_ordinary_facts

    with connection.cursor(row_factory=tuple_row) as cursor:
        stored = cursor.execute(
            """
            select audit.target_trade_date, audit.membership_sha256, audit.item_count, audit.membership, audit.receipt,
                   version.catalog_version, version.content_sha256, version.authority_input_id,
                   version.authority_content_sha256, version.authority_provider, version.fresh_through,
                   version.provisional_count, version.conflict_count, version.row_count, version.status
            from audit.stock_catalog_v2_rehearsal audit
            join readmodel.stock_catalog_dated_rehearsal dated using (receipt_sha256)
            join readmodel.stock_catalog_version version using (catalog_version)
            where dated.receipt_sha256 = %s
            """, (pin,),
        ).fetchone()
        require(stored is not None, "the pinned dated catalog is not staged")
        target, membership_pin, count, membership, receipt, *metadata = stored
        require(target == day and _canonical_sha256(receipt) == pin and
                _canonical_sha256(membership) == membership_pin and count == len(membership)
                and receipt["membership_sha256"] == membership_pin and receipt["target_trade_date"] == day.isoformat()
                and receipt["decision"] == "evidence-verified" and receipt["cutoff"] == CUTOFF_ID
                and receipt["blockers"] == [] and receipt["production_admission"] is False,
                "the staged catalog evidence differs from the pinned dated receipt")
        content, expected_rows = dated_catalog_identity(pin, day, membership)
        catalog_version = f"mhc-v2-{content}"
        require(tuple(metadata) == (catalog_version, content, pin, membership_pin, "exchange_catalog_v2", day,
                                    0, 0, count, "healthy"),
                "the staged catalog metadata differs from the pinned dated receipt")
        rows = cursor.execute(
            """
            select code, name, exchange, list_status, list_date, delist_date, market, industry, listing_board, area
            from readmodel.stock_catalog_item where catalog_version = %s order by code
            """, (catalog_version,),
        ).fetchall()
        require(rows == expected_rows, "the staged catalog rows differ from the pinned dated receipt")
    release = receipt["release"]
    require(release.get("archive_stock_backfill_dependencies_verified") is True and all(
        isinstance(release.get(key), str) and SHA256.fullmatch(release[key])
        for key in ("archive_sha256", "ordinary_facts_review_sha256", "dated_rehearsal_schema_sha256",
                    "lifecycle_reviewer_sha256")
    ), "the staged catalog lacks an approved release and ordinary facts review")
    runtime_files = {
        "ordinary_preflight_sha256": "preflight.py",
        "ordinary_recovery_sha256": "recover.py",
        "ordinary_export_sha256": "publish_impl.py",
        "lifecycle_reviewer_sha256": "lifecycle_review.py",
    }
    for field, filename in runtime_files.items():
        require(runtime_member_sha256.get(filename) == release.get(field),
                f"running ordinary export member differs from the approved release: {filename}")
    reviewed = validate_ordinary_facts(facts_review, day, membership)
    require(receipt.get("ordinary_facts_review") == reviewed,
            "the staged catalog is bound to a different ordinary facts review")
    result = {
        "catalog_version": catalog_version, "receipt_sha256": pin, "membership_sha256": membership_pin,
        "archive_sha256": release["archive_sha256"],
        "ordinary_facts_review_sha256": release["ordinary_facts_review_sha256"],
        "roster_sha256": reviewed["roster_sha256"], "ordinary_facts_sha256": reviewed["ordinary_facts_sha256"],
        "excluded_security": reviewed["excluded_security"],
    }
    if day == lifecycle_review_module.FORMAL_DATED_RECOVERY_DAY:
        result["source_provenance_sha256"] = lifecycle_review_module.validate_catalog_originals_proof(receipt)
    return result


def inspect_snapshot(connection, report: dict, snapshot: dict, facts: dict, database: str,
                     *, dated_review: tuple[str, dict] | None = None) -> dict:
    require(recovery_writer is not None, "the recovery module has not been loaded")
    day = date.fromisoformat(report["target_trade_date"])
    daily, bands = recovery_writer.checked_payload(facts)
    with connection.transaction(), connection.cursor() as cursor:
        cursor.execute("set transaction isolation level repeatable read read only")
        cursor.execute("set local statement_timeout = '60s'")
        current = cursor.execute("select current_database() as name, host(inet_server_addr()) as address").fetchone()
        require(current["name"] == database, f"connected to a different database: {current['name']}")
        if dated_review is not None:
            require(database.endswith("_rehearsal") and
                    (current["address"] is None or ip_address(current["address"]).is_loopback),
                    "ordinary publication requires a local database named *_rehearsal")
        exists, _, ready = recovery_writer.stored_coverage_scope(cursor, report, snapshot, apply=False)
        require(ready and exists, "the dated coverage receipt has not been committed")
        require(not recovery_writer.check_reference(cursor, snapshot, report), "a reviewed identity is still missing")
        require(recovery_writer.read_target(cursor, "stock_daily_1d", recovery_writer.DAILY_COLUMNS, day) == daily,
                "the committed daily rows or adjustment factors differ from the reviewed facts")
        require(recovery_writer.read_target(cursor, "stock_price_band_daily", recovery_writer.BAND_COLUMNS, day) == bands,
                "the committed price bands differ from the reviewed facts")
        coverage = inspect_stock_daily_day(connection, day)
        expected = {market: {"expected": counts["priced"], "complete": counts["priced"]}
                    for market, counts in report["scope_counts"].items() if counts["priced"]}
        require(coverage == expected, "reviewed day coverage is not complete")
        _, _, source_version = _dataset_state(connection)
        observed = {"trade_date": day.isoformat(), "source_daily_dataset_version": source_version,
                    "coverage": coverage, "daily": daily, "bands": bands}
        if dated_review is not None:
            _, ordinary_facts = dated_review
            dated = inspect_dated_catalog(connection, day, *dated_review)
            excluded = dated["excluded_security"]
            key = (excluded["market"], excluded["code"])
            del daily[key]
            del bands[key]
            require(len(daily) == ordinary_facts["scope_counts"]["daily"]
                    and len(bands) == ordinary_facts["scope_counts"]["price_bands"]
                    and [list(item) for item in sorted(bands.keys() - daily.keys())]
                    == ordinary_facts["unpriced_listed_securities"],
                    "ordinary export differs from the approved facts scope")
            priced = Counter(market for market, _ in daily)
            observed["coverage"] = {market: {"expected": count, "complete": count} for market, count in priced.items()}
            observed["dated_catalog"] = dated
    return observed


def build_table(record: dict, day: date, columns: tuple[str, ...], fields: dict, schema_version: str) -> pa.Table:
    rows = [{"market": market, "code": code, "trade_date": day, **dict(zip(columns, values, strict=True))}
            for (market, code), values in sorted(record.items())]
    schema = pa.schema([*KEY_FIELDS, *((column, fields[column]) for column in columns)],
                       metadata={b"schema_version": schema_version.encode()})
    return pa.Table.from_pylist(rows, schema=schema)


def digest(path: Path) -> str:
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def verify_reusable_directory(path: Path, manifest_bytes: bytes, files: list[dict]) -> None:
    require(path.is_dir() and not path.is_symlink(), f"publication path is not a regular directory: {path.name}")
    require({child.name for child in path.iterdir()} == {"manifest.json", *(item["path"] for item in files)},
            f"existing publication has unexpected files: {path.name}")
    manifest = path / "manifest.json"
    require(manifest.is_file() and not manifest.is_symlink() and manifest.read_bytes() == manifest_bytes,
            f"existing publication manifest differs: {path.name}")
    for item in files:
        file = path / item["path"]
        require(file.is_file() and not file.is_symlink() and file.stat().st_size == item["bytes"]
                and digest(file) == item["sha256"], f"existing publication file differs: {file.name}")


def promote_without_replacing(staging: Path, final: Path) -> None:
    if os.name == "nt":
        os.rename(staging, final)
        return
    require(sys.platform.startswith("linux"), "atomic no-replace publication requires Linux or Windows")
    import ctypes

    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    require(renameat2 is not None, "atomic no-replace publication requires renameat2")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    at_fdcwd = -100
    rename_noreplace = 1
    if renameat2(at_fdcwd, os.fsencode(staging), at_fdcwd, os.fsencode(final), rename_noreplace):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), final)


def publish(output_root: Path, report: dict, observed: dict) -> dict:
    root = output_root.expanduser().resolve()
    parent = root / FOLDER
    parent.mkdir(parents=True, exist_ok=True)
    require(parent.resolve().parent == root and not parent.is_symlink(), "publication folder is linked elsewhere")
    day = date.fromisoformat(observed["trade_date"])
    dated_catalog = observed.get("dated_catalog")
    artifact_format = ORDINARY_FORMAT if dated_catalog is not None else FORMAT
    tables = {
        "stock_daily_1d.parquet": build_table(observed["daily"], day, recovery_writer.DAILY_COLUMNS, DAILY_FIELDS, artifact_format),
        "stock_price_band_daily.parquet": build_table(observed["bands"], day, recovery_writer.BAND_COLUMNS, BAND_FIELDS, artifact_format),
    }
    with TemporaryDirectory(prefix=".building-", dir=parent) as temporary:
        staging = Path(temporary)
        files = []
        for name, table in tables.items():
            path = staging / name
            pq.write_table(table, path, compression="zstd", use_dictionary=["market", "code"])
            require(pq.ParquetFile(path).read().equals(table, check_metadata=True), f"Parquet readback failed: {name}")
            files.append({"path": name, "rows": table.num_rows, "bytes": path.stat().st_size, "sha256": digest(path)})
        identity = {
            "format": artifact_format, "trade_date": day.isoformat(),
            "source_daily_dataset_version": observed["source_daily_dataset_version"],
            "source_fact_replay_archive_sha256": report["native_release_archive_sha256"],
            "evidence": {key: report[key] for key in ("reference_sha256", "notice_receipt_sha256",
                                                     "fact_rehearsal_sha256")},
            "coverage": observed["coverage"], "files": files,
            "global_publication": False, "catalog_authority_granted": False,
        }
        prefix = "mhsd-v1-"
        if dated_catalog is not None:
            identity["dated_catalog"] = dated_catalog
            prefix = "mhsd-v2-"
        publication_id = prefix + sha256(encode(identity)).hexdigest()
        manifest = identity | {"publication_id": publication_id}
        manifest_bytes = encode(manifest)
        (staging / "manifest.json").write_bytes(manifest_bytes)
        final = parent / publication_id
        try:
            promote_without_replacing(staging, final)
        except FileExistsError:
            # A concurrent writer may have committed the same immutable version.
            pass
        verify_reusable_directory(final, manifest_bytes, files)
    return {"root": str(final), **manifest}


def _load_ordinary_runtime() -> None:
    global recovery_preflight, recovery_writer
    import importlib

    recovery_preflight = importlib.import_module("preflight")
    recovery_writer = importlib.import_module("recover")


def main() -> int:
    global recovery_preflight, recovery_writer, lifecycle_review_module, runtime_member_sha256
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trade-date", required=True)
    for argument in ("reference", "notices", "facts"):
        parser.add_argument("--" + argument, type=Path, required=True)
        parser.add_argument("--" + argument + "-sha256", required=True)
    parser.add_argument("--expect-database", required=True)
    parser.add_argument("--output-root", required=True, type=Path)
    parser.add_argument("--dated-catalog-receipt-sha256",
                        help="independently retained staged catalog receipt for a local ordinary A-share export")
    parser.add_argument("--ordinary-facts", type=Path, help="reviewed ordinary A-share draft manifest")
    parser.add_argument("--ordinary-facts-sha256", help="expected digest of the ordinary A-share draft manifest")
    args = parser.parse_args()
    try:
        dated = args.dated_catalog_receipt_sha256
        supplied = (dated, args.ordinary_facts, args.ordinary_facts_sha256)
        require(all(value is not None for value in supplied) or all(value is None for value in supplied),
                "ordinary publication requires the dated receipt, ordinary facts path and ordinary facts SHA-256 together")
        require(dated is None or SHA256.fullmatch(dated) is not None, "invalid dated catalog receipt SHA-256")
        if dated is not None:
            require(config.DB_NAME == args.expect_database,
                    f"configured database does not match the expected database: {config.DB_NAME}")
            runtime_state = sys.modules.get("_markethub_dated_export_runtime")
            require(runtime_state is not None and hasattr(runtime_state, "connection"),
                    "dated publication must be launched through the receipt-verifying entry point")
            recovery_preflight = importlib.import_module("preflight")
            recovery_writer = importlib.import_module("recover")
            lifecycle_review_module = importlib.import_module("lifecycle_review")
            runtime_member_sha256 = runtime_state.member_sha256
        else:
            _load_ordinary_runtime()
        report, snapshot, facts = recovery_preflight.prepare_recovery(args)
        dated_review = (dated, recovery_preflight.review_ordinary_facts(args, broad=facts)) if dated is not None else None
        if dated is not None:
            connection = runtime_state.connection
            observed = inspect_snapshot(connection, report, snapshot, facts, args.expect_database,
                                        dated_review=dated_review)
        else:
            with psycopg.connect(host=config.DB_HOST, port=config.DB_PORT, dbname=config.DB_NAME,
                                 user=config.DB_USER, password=config.DB_PASSWORD,
                                 connect_timeout=config.DB_CONNECT_TIMEOUT, row_factory=dict_row) as connection:
                observed = inspect_snapshot(connection, report, snapshot, facts, args.expect_database)
        print(json.dumps(publish(args.output_root, report, observed), ensure_ascii=False, sort_keys=True))
    except (ImportError, RuntimeError, OSError, TypeError, KeyError, ValueError, psycopg.Error) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
