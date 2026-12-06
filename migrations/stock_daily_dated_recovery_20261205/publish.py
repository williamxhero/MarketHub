"""Export one committed recovery day as immutable, versioned Parquet files."""

from __future__ import annotations

import argparse
from datetime import date
from hashlib import file_digest, sha256
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from psycopg.rows import dict_row
import pyarrow as pa
import pyarrow.parquet as pq

from preflight import add_evidence_arguments, prepare_recovery, require
from quotemux.infra.db import config
from recover import BAND_COLUMNS, DAILY_COLUMNS, check_reference, checked_payload, read_target, stored_coverage_scope
from services.daily_coverage_read_model import _dataset_state, inspect_stock_daily_day


FORMAT = "markethub-reviewed-stock-day-v1"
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


def encode(document: dict) -> bytes:
    return (json.dumps(document, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
                       allow_nan=False) + "\n").encode("utf-8")


def inspect_snapshot(connection, report: dict, snapshot: dict, facts: dict, database: str) -> dict:
    day = date.fromisoformat(report["target_trade_date"])
    daily, bands = checked_payload(facts)
    with connection.transaction(), connection.cursor() as cursor:
        cursor.execute("set transaction isolation level repeatable read read only")
        cursor.execute("set local statement_timeout = '60s'")
        current = cursor.execute("select current_database() as name").fetchone()["name"]
        require(current == database, f"connected to a different database: {current}")
        exists, _, ready = stored_coverage_scope(cursor, report, snapshot, apply=False)
        require(ready and exists, "the dated coverage receipt has not been committed")
        require(not check_reference(cursor, snapshot, report), "a reviewed identity is still missing")
        require(read_target(cursor, "stock_daily_1d", DAILY_COLUMNS, day) == daily,
                "the committed daily rows or adjustment factors differ from the reviewed facts")
        require(read_target(cursor, "stock_price_band_daily", BAND_COLUMNS, day) == bands,
                "the committed price bands differ from the reviewed facts")
        coverage = inspect_stock_daily_day(connection, day)
        expected = {market: {"expected": counts["priced"], "complete": counts["priced"]}
                    for market, counts in report["scope_counts"].items() if counts["priced"]}
        require(coverage == expected, "reviewed day coverage is not complete")
        _, _, source_version = _dataset_state(connection)
    return {"trade_date": day.isoformat(), "source_daily_dataset_version": source_version,
            "coverage": coverage, "daily": daily, "bands": bands}


def build_table(record: dict, day: date, columns: tuple[str, ...], fields: dict) -> pa.Table:
    rows = [{"market": market, "code": code, "trade_date": day, **dict(zip(columns, values, strict=True))}
            for (market, code), values in sorted(record.items())]
    schema = pa.schema([*KEY_FIELDS, *((column, fields[column]) for column in columns)],
                       metadata={b"schema_version": FORMAT.encode()})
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
    tables = {
        "stock_daily_1d.parquet": build_table(observed["daily"], day, DAILY_COLUMNS, DAILY_FIELDS),
        "stock_price_band_daily.parquet": build_table(observed["bands"], day, BAND_COLUMNS, BAND_FIELDS),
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
            "format": FORMAT, "trade_date": day.isoformat(),
            "source_daily_dataset_version": observed["source_daily_dataset_version"],
            "source_fact_replay_archive_sha256": report["native_release_archive_sha256"],
            "evidence": {key: report[key] for key in ("reference_sha256", "notice_receipt_sha256",
                                                     "fact_rehearsal_sha256")},
            "coverage": observed["coverage"], "files": files,
            "global_publication": False, "catalog_authority_granted": False,
        }
        publication_id = "mhsd-v1-" + sha256(encode(identity)).hexdigest()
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_evidence_arguments(parser)
    parser.add_argument("--expect-database", required=True)
    parser.add_argument("--output-root", required=True, type=Path)
    args = parser.parse_args()
    try:
        report, snapshot, facts = prepare_recovery(args)
        with psycopg.connect(host=config.DB_HOST, port=config.DB_PORT, dbname=config.DB_NAME,
                             user=config.DB_USER, password=config.DB_PASSWORD,
                             connect_timeout=config.DB_CONNECT_TIMEOUT, row_factory=dict_row) as connection:
            observed = inspect_snapshot(connection, report, snapshot, facts, args.expect_database)
        print(json.dumps(publish(args.output_root, report, observed), ensure_ascii=False, sort_keys=True))
    except (RuntimeError, OSError, TypeError, KeyError, ValueError, psycopg.Error) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
