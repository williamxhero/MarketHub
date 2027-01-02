from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
from psycopg.rows import dict_row

_MARKETHUB_API_SRC = Path(__file__).resolve().parents[2] / "services" / "markethub_api" / "src"
if str(_MARKETHUB_API_SRC) not in sys.path:
    sys.path.insert(0, str(_MARKETHUB_API_SRC))
_QUOTEMUX_SRC = Path(__file__).resolve().parents[3] / "QuoteMux" / "src"
if str(_QUOTEMUX_SRC) not in sys.path:
    sys.path.insert(0, str(_QUOTEMUX_SRC))
_QUOTEMUX_PACKAGES = Path(__file__).resolve().parents[3] / "QuoteMux_Packages"
if str(_QUOTEMUX_PACKAGES) not in sys.path:
    sys.path.insert(0, str(_QUOTEMUX_PACKAGES))

from quotemux.stock_scope import scoped_stock_code
from services.daily_coverage_read_model import (
    _CHECK_DATED_SCOPE_SQL,
    _COVERAGE_STATE_SELECT_SQL,
    STOCK_DAILY_COVERAGE_SCOPE,
    _REVIEWED_SCOPE_CTES_SQL,
    _ordinary_a_share_sql,
    ensure_current_stock_daily_coverage,
    inspect_stock_daily_day,
    mark_stock_daily_publication_online,
)
from services.dataset_versions import (
    DATED_RECOVERY_FORMAL_PINS,
    STOCK_DAILY_SCOPE,
    dataset_version_from_state,
    has_current_stock_daily_scope,
)
from services.market_data_version import current_market_data_version

try:
    from scripts.publisher.stock_daily_partition_lifecycle import (
        PARTITION_SCHEMA_VERSION,
        PARTITION_SOURCE_IDENTITY_VERSION,
        canonical_records_sha256,
        discover_reusable_partitions,
        materialize_reused_partition,
        partition_key,
        plan_partition,
    )
except ModuleNotFoundError:  # pragma: no cover - used by the standalone deployed copy
    publisher_directory = str(Path(__file__).resolve().parent)
    if publisher_directory not in sys.path:
        sys.path.insert(0, publisher_directory)
    from stock_daily_partition_lifecycle import (
        PARTITION_SCHEMA_VERSION,
        PARTITION_SOURCE_IDENTITY_VERSION,
        canonical_records_sha256,
        discover_reusable_partitions,
        materialize_reused_partition,
        partition_key,
        plan_partition,
    )


DATASET_ID = "stock_daily_1d"
SCHEMA_VERSION = "markethub-stock-daily-parquet-v1"
PUBLISH_LOCK_NAME = "markethub-stock-daily-parquet-publish"
DATED_RECOVERY_DATE = date(2026, 11, 19)
LOGGER = logging.getLogger(__name__)
_SOURCE_FLOAT_FIELDS = frozenset(
    {
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "pre_close",
        "change",
        "pct_chg",
        "adj_factor",
    }
)

BARS_SCHEMA = pa.schema(
    [
        ("market", pa.string()),
        ("code", pa.string()),
        ("trade_date", pa.date32()),
        ("open", pa.float64()),
        ("high", pa.float64()),
        ("low", pa.float64()),
        ("close", pa.float64()),
        ("volume", pa.float64()),
        ("amount", pa.float64()),
        ("is_suspended", pa.bool_()),
        ("is_st", pa.bool_()),
        ("pre_close", pa.float64()),
        ("change", pa.float64()),
        ("pct_chg", pa.float64()),
        ("adj_factor", pa.float64()),
        ("loaded_at", pa.timestamp("us", tz="UTC")),
    ],
    metadata={b"schema_version": SCHEMA_VERSION.encode()},
)
COVERAGE_SCHEMA = pa.schema(
    [
        ("market", pa.string()),
        ("code", pa.string()),
        ("expected_rows", pa.int32()),
        ("actual_rows", pa.int32()),
        ("missing_rows", pa.int32()),
        ("missing_trade_dates", pa.list_(pa.date32())),
        ("complete", pa.bool_()),
    ],
    metadata={b"schema_version": SCHEMA_VERSION.encode()},
)

# Keep zero-bar coverage entries for listed, suspended A shares while using the
# same dated priced universe and fact checks as the independent coverage model.
_COVERAGE_SQL = f"""
with bounds as (select %s::date as first, %s::date as end_exclusive),
query_read_daily_state as materialized ({_COVERAGE_STATE_SELECT_SQL}),
mismatch as materialized ({_CHECK_DATED_SCOPE_SQL}),
candidate_scopes as materialized (
    select scope.* from audit.stock_daily_recovery_scope scope cross join bounds
    where scope.trade_date>=bounds.first and scope.trade_date<bounds.end_exclusive
), {_REVIEWED_SCOPE_CTES_SQL},
coverage_keys as (
    select market,code from query_read_daily_state
    union
    select market,code from reviewed_identities
    where ordinary and valid_identity and kind='halted'
    union
    select s.market,s.code from ref.stock s cross join bounds
    where {_ordinary_a_share_sql('s.market', 's.code')}
      and s.identity_status='authoritative'
      and exists (
          select 1 from ref.trade_calendar day
          where day.exchange='SHSE' and day.is_open
            and day.trade_date>=bounds.first and day.trade_date<bounds.end_exclusive
            and s.listed_date<=day.trade_date
            and (s.delisted_date is null or day.trade_date<s.delisted_date)
            and not exists (select 1 from scopes scope where scope.trade_date=day.trade_date)
      )
)
select u.market,u.code,count(state.trade_date)::int as expected_rows,
       coalesce(sum(state.actual_rows),0)::int as actual_rows,
       count(*) filter(where state.actual_rows=0)::int as missing_rows,
       coalesce(array_agg(state.trade_date order by state.trade_date)
                filter(where state.actual_rows=0),'{{}}'::date[]) as missing_trade_dates,
       coalesce(bool_and(state.actual_rows=1 and state.valid_rows=1),true) as complete,
       count(*) filter(where state.actual_rows>1)::int as duplicate_rows,
       (select row_to_json(mismatch) from mismatch) as scope_mismatch
from coverage_keys u left join query_read_daily_state state using (market,code)
group by u.market,u.code order by u.market,u.code
"""

_BARS_SQL = f"""
with query_read_daily_state as materialized ({_COVERAGE_STATE_SELECT_SQL})
select b.market,b.code,b.trade_date,b.open,b.high,b.low,b.close,b.volume,b.amount,
       coalesce(b.is_suspended,false) as is_suspended,coalesce(b.is_st,false) as is_st,
       b.pre_close,b.change,b.pct_chg,b.adj_factor,b.loaded_at
from query_read_daily_state expected
join fact.stock_daily_1d b using (market,code,trade_date)
where expected.actual_rows=1 and expected.valid_rows=1
order by b.trade_date,b.code,b.market
"""


def _stable_source_row(row: dict[str, object]) -> dict[str, object]:
    """Return source facts used for partition identity.

    ``loaded_at`` is ingestion metadata and changes when an existing fact is
    refreshed. It remains in the published Parquet row, but must not make an
    otherwise unchanged frozen partition look mutable.
    """
    return {
        key: (float(value) if key in _SOURCE_FLOAT_FIELDS and value is not None else value)
        for key, value in row.items()
        if key != "loaded_at"
    }


def _connect(*, autocommit: bool = False) -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=os.environ["MARKETHUB_DB_HOST"],
        port=int(os.environ["MARKETHUB_DB_PORT"]),
        dbname=os.environ["MARKETHUB_DB_NAME"],
        user=os.environ["MARKETHUB_DB_USER"],
        password=os.environ["MARKETHUB_DB_PASSWORD"],
        connect_timeout=10,
        row_factory=dict_row,
        autocommit=autocommit,
        application_name="markethub-stock-daily-publisher",
    )


def _publish_lock_timeout_seconds() -> float:
    timeout = float(os.getenv("MARKETHUB_PARQUET_PUBLISH_LOCK_TIMEOUT_SECONDS", "60"))
    if not 0 <= timeout <= 3600:
        raise ValueError(
            "MARKETHUB_PARQUET_PUBLISH_LOCK_TIMEOUT_SECONDS must be between 0 and 3600"
        )
    return timeout


@contextmanager
def _publication_lock() -> Iterator[None]:
    timeout = _publish_lock_timeout_seconds()
    deadline = time.monotonic() + timeout
    with _connect(autocommit=True) as connection:
        while True:
            row = connection.execute(
                "select pg_try_advisory_lock(hashtext(%s)) as acquired",
                (PUBLISH_LOCK_NAME,),
            ).fetchone()
            if bool(row["acquired"]):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"stock daily Parquet publication lock timeout after {timeout:.3f}s; another publisher is active"
                )
            LOGGER.warning(
                "waiting for stock daily Parquet publication lock remaining_seconds=%.3f", remaining
            )
            time.sleep(min(1.0, remaining))
        try:
            LOGGER.info("acquired stock daily Parquet publication lock")
            yield
        finally:
            connection.execute("select pg_advisory_unlock(hashtext(%s))", (PUBLISH_LOCK_NAME,))
            LOGGER.info("released stock daily Parquet publication lock")


def _version(dataset_id: str, baseline_id: str, generation: int) -> str:
    return dataset_version_from_state(dataset_id, baseline_id, generation)


def _dataset_state(connection: psycopg.Connection[Any]) -> tuple[str, int, str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "select baseline_id,generation from audit.dataset_version_state where dataset_id=%s",
            (DATASET_ID,),
        )
        row = cursor.fetchone()
    if row is None:
        raise RuntimeError("stock_daily_1d dataset version state is not installed")
    baseline, generation = str(row["baseline_id"]), int(row["generation"])
    return baseline, generation, _version(DATASET_ID, baseline, generation)


def _market_version(_: psycopg.Connection[Any] | None = None) -> str:
    """Read the same health token that public API consumers must provide."""
    version = current_market_data_version()
    if version == "":
        raise RuntimeError("market data version unavailable")
    return version


def _current_versions() -> tuple[str, str]:
    with _connect() as connection:
        connection.execute("set transaction isolation level repeatable read read only")
        _, _, dataset_version = _dataset_state(connection)
        market_version = _market_version(connection)
        connection.rollback()
    return dataset_version, market_version


def _require_version_unchanged(kind: str, started: str, ended: str) -> None:
    """Reject a publication whose source snapshot advanced while it was built."""
    if started != ended:
        raise RuntimeError(f"{kind} changed during publish: start={started} end={ended}")


def _months(start: date, end: date) -> Iterator[tuple[date, date]]:
    current = start.replace(day=1)
    while current <= end:
        following = date(
            current.year + (current.month == 12), 1 if current.month == 12 else current.month + 1, 1
        )
        yield max(current, start), min(following, end + date.resolution)
        current = following


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_published_manifest(
    path: Path, dataset_version: str
) -> dict[str, object]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"published manifest is unreadable: {path}") from exc
    if not isinstance(manifest, dict):
        raise RuntimeError(f"published manifest is not an object: {path}")
    partitions = manifest.get("partitions")
    if (
        manifest.get("dataset_id") != DATASET_ID
        or manifest.get("dataset_version") != dataset_version
        or not isinstance(partitions, list)
        or not all(isinstance(partition, dict) for partition in partitions)
        or not has_current_stock_daily_scope(manifest)
        or any(partition.get("source_identity_version") != PARTITION_SOURCE_IDENTITY_VERSION
               for partition in partitions)
    ):
        raise RuntimeError(f"published manifest identity mismatch: {path}")
    return manifest


def _rebind_existing_manifest(
    final_root: Path, manifest: dict[str, object], market_version: str
) -> dict[str, object]:
    """Change only the market-version binding while preserving immutable files."""
    manifest_path = final_root / "manifest.json"
    if manifest.get("market_data_version") == market_version:
        return manifest
    old_market_version = str(manifest.get("market_data_version", ""))
    if old_market_version.startswith("mhf-v1-"):
        history = final_root / "manifests"
        history.mkdir(exist_ok=True)
        old_path = history / f"{old_market_version}.json"
        if not old_path.exists():
            old_path.write_bytes(manifest_path.read_bytes())
    rebound = dict(manifest)
    rebound["market_data_version"] = market_version
    rebound["published_at_utc"] = datetime.now(UTC)
    temporary = final_root / f".manifest-{uuid.uuid4().hex}.tmp"
    temporary.write_text(
        json.dumps(rebound, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    os.replace(temporary, manifest_path)
    return rebound


def _verify_existing_publication(
    connection: psycopg.Connection[Any],
    final_root: Path,
    manifest: dict[str, object],
    first: date,
    last: date,
) -> None:
    """Re-check every frozen month before a metadata-only rebind.

    A dataset version is expected to be immutable.  Re-reading the source identities
    here catches an incorrectly unchanged generation and fails closed instead of
    silently advertising a stale or modified frozen publication.
    """
    if not has_current_stock_daily_scope(manifest):
        raise RuntimeError("existing publication market scope differs from ordinary SHSE/SZSE A shares")
    expected_range = {"start": first.isoformat(), "end": last.isoformat()}
    if manifest.get("range") != expected_range:
        raise RuntimeError(
            f"existing immutable publication has different bounds: {final_root}; "
            f"recorded={manifest.get('range')} expected={expected_range}"
        )
    partitions = manifest.get("partitions")
    months = list(_months(first, last))
    if not isinstance(partitions, list) or len(partitions) != len(months):
        raise RuntimeError("existing publication does not contain all expected partitions")
    files = []
    for partition, (start, end) in zip(partitions, months, strict=True):
        if not isinstance(partition, dict) or partition.get("status") != "frozen":
            raise RuntimeError("existing publication contains a non-frozen partition")
        if (
            partition.get("start") != start.isoformat()
            or partition.get("end_exclusive") != end.isoformat()
            or partition.get("partition_key") != partition_key(start, end)
            or partition.get("schema_version") != PARTITION_SCHEMA_VERSION
            or partition.get("source_identity_version") != PARTITION_SOURCE_IDENTITY_VERSION
        ):
            raise RuntimeError("existing publication partition bounds differ from expected")
        partition_files = partition.get("files")
        expected_dir = f"year={start.year:04d}/month={start.month:02d}"
        if (
            not isinstance(partition_files, list)
            or len(partition_files) != 2
            or not all(isinstance(item, dict) for item in partition_files)
            or {item.get("path") for item in partition_files}
            != {f"{expected_dir}/bars.parquet", f"{expected_dir}/coverage.parquet"}
        ):
            raise RuntimeError("existing publication partition files differ from expected")
        files.extend(partition_files)
        for file_item in partition_files:
            path = (final_root / str(file_item["path"])).resolve()
            if final_root not in path.parents:
                raise RuntimeError("existing publication file escapes its immutable root")
            if (not path.is_file() or type(file_item.get("bytes")) is not int
                    or path.stat().st_size != file_item["bytes"]
                    or _sha256(path) != str(file_item.get("sha256", ""))):
                raise RuntimeError(f"existing publication file changed: {path}")
        rows, source_sha = _bars_identity(connection, start, end)
        _, expected_rows, coverage_sha = _coverage_identity(connection, start, end)
        if rows != int(partition.get("rows", -1)) or expected_rows != rows:
            raise RuntimeError(
                f"existing frozen partition row identity changed: {partition.get('partition_key')}"
            )
        if source_sha != partition.get("source_sha256") or coverage_sha != partition.get("coverage_sha256"):
            raise RuntimeError(
                f"existing frozen partition content identity changed: {partition.get('partition_key')}"
            )
        _verify_parquet_partition(final_root, partition_files, start, end, source_sha, coverage_sha)
    if manifest.get("files") != files:
        raise RuntimeError("existing publication file index differs from its partitions")


def _file_record(root: Path, path: Path, rows: int, dataset_version: str) -> dict[str, object]:
    relative_path = path.relative_to(root).as_posix()
    return {
        "path": relative_path,
        "url": f"/api/exports/{DATASET_ID}/{dataset_version}/files/{relative_path}",
        "rows": rows,
        "bytes": path.stat().st_size,
        "sha256": _sha256(path),
    }


def _verified_parquet_rows(
    path: Path, schema: pa.Schema, expected_rows: int, start: date, end: date,
) -> Iterator[dict[str, object]]:
    parquet = pq.ParquetFile(path)
    actual_schema = parquet.schema_arrow
    if (parquet.metadata.num_rows != expected_rows or not actual_schema.equals(schema)
            or actual_schema.metadata != schema.metadata):
        raise RuntimeError(f"stock daily Parquet shape differs from its receipt: {path}")
    for batch in parquet.iter_batches():
        for row in batch.to_pylist():
            market, code = row["market"], row["code"]
            try:
                valid = (market in ("SHSE", "SZSE") and isinstance(code, str) and code != "000000"
                         and scoped_stock_code(code, market) == code)
            except ValueError:
                valid = False
            if not valid:
                raise RuntimeError(f"stock daily Parquet contains an invalid A-share identity: {market}:{code}")
            if "trade_date" in row and (row["trade_date"] is None or not start <= row["trade_date"] < end):
                raise RuntimeError(f"stock daily Parquet trade date is outside its partition: {path}")
            yield row


def _require_partition_files(files: object, start: date) -> None:
    part = f"year={start.year:04d}/month={start.month:02d}"
    if (
        not isinstance(files, list)
        or len(files) != 2
        or not all(isinstance(item, dict) and isinstance(item.get("path"), str) for item in files)
        or {item["path"] for item in files} != {f"{part}/bars.parquet", f"{part}/coverage.parquet"}
    ):
        raise RuntimeError("stock daily partition does not contain its expected Parquet files")


def _verify_parquet_partition(
    root: Path, files: list[dict[str, object]], start: date, end: date,
    source_sha: object, coverage_sha: object,
) -> None:
    part = f"year={start.year:04d}/month={start.month:02d}"
    names = {f"{part}/bars.parquet": (BARS_SCHEMA, source_sha),
             f"{part}/coverage.parquet": (COVERAGE_SCHEMA, coverage_sha)}
    _require_partition_files(files, start)
    root = root.resolve()
    for item in files:
        relative = str(item["path"])
        schema, expected = names[relative]
        path = (root / relative).resolve()
        if root not in path.parents:
            raise RuntimeError("stock daily Parquet file escapes its partition root")
        if type(item.get("rows")) is not int or item["rows"] < 0:
            raise RuntimeError(f"invalid stock daily Parquet row count: {path}")
        rows = _verified_parquet_rows(path, schema, item["rows"], start, end)
        records = (_stable_source_row(row) for row in rows) if schema is BARS_SCHEMA else rows
        if canonical_records_sha256(records) != expected:
            raise RuntimeError(f"stock daily Parquet contents differ from source evidence: {path}")


def _write_bars(
    connection: psycopg.Connection[Any],
    path: Path,
    start: date,
    end: date,
    compression: str,
    target_bytes: int,
) -> tuple[int, str]:
    row_group_rows = max(10_000, target_bytes // 192)
    count = 0
    identity = hashlib.sha256()
    with connection.cursor(name=f"stock_daily_publish_{uuid.uuid4().hex}") as cursor:
        cursor.execute(_BARS_SQL, (start, end - timedelta(days=1)))
        with pq.ParquetWriter(
            path,
            BARS_SCHEMA,
            compression=compression,
            use_dictionary=["market", "code"],
            write_statistics=True,
        ) as writer:
            while True:
                rows = cursor.fetchmany(row_group_rows)
                if not rows:
                    break
                batch = [dict(row) for row in rows]
                for row in batch:
                    identity.update(
                        json.dumps(
                            _stable_source_row(row),
                            ensure_ascii=True,
                            sort_keys=True,
                            separators=(",", ":"),
                            default=str,
                        ).encode("utf-8")
                    )
                    identity.update(b"\n")
                table = pa.Table.from_pylist(batch, schema=BARS_SCHEMA)
                writer.write_table(table, row_group_size=len(rows))
                count += len(rows)
    return count, identity.hexdigest()


def _coverage_identity(
    connection: psycopg.Connection[Any], start: date, end: date
) -> tuple[list[dict[str, object]], int, str]:
    with connection.cursor() as cursor:
        last = end - timedelta(days=1)
        cursor.execute(_COVERAGE_SQL, (start, end, start, last, start, last))
        rows = cursor.fetchall()
    if not rows:
        raise RuntimeError(f"empty all_a coverage: {start}..{end}")
    if rows[0]["scope_mismatch"] is not None:
        raise RuntimeError(f"reviewed stock daily coverage differs from the current roster: {rows[0]['scope_mismatch']}")
    missing = sum(int(row["missing_rows"]) for row in rows)
    duplicates = sum(int(row["duplicate_rows"]) for row in rows)
    if missing or duplicates or any(not bool(row["complete"]) for row in rows):
        bad = [
            {
                "code": row["code"],
                "missing": row["missing_rows"],
                "dates": row["missing_trade_dates"][:10],
            }
            for row in rows
            if not row["complete"]
        ][:20]
        raise RuntimeError(
            f"coverage incomplete start={start} end={end} missing={missing} duplicates={duplicates} bad={bad}"
        )
    records = [
        {
            key: row[key]
            for key in (
                "market",
                "code",
                "expected_rows",
                "actual_rows",
                "missing_rows",
                "missing_trade_dates",
                "complete",
            )
        }
        for row in rows
    ]
    return records, sum(int(row["actual_rows"]) for row in rows), canonical_records_sha256(records)


def _coverage(
    connection: psycopg.Connection[Any], path: Path, start: date, end: date, compression: str
) -> tuple[int, int, str]:
    records, expected_bars, identity = _coverage_identity(connection, start, end)
    pq.write_table(
        pa.Table.from_pylist(records, schema=COVERAGE_SCHEMA),
        path,
        compression=compression,
        use_dictionary=["market", "code"],
    )
    return len(records), expected_bars, identity


def _bars_identity(connection: psycopg.Connection[Any], start: date, end: date) -> tuple[int, str]:
    """Hash source rows after coercion to the published Parquet value types."""
    count = 0
    digest = hashlib.sha256()
    with connection.cursor(name=f"stock_daily_identity_{uuid.uuid4().hex}") as cursor:
        cursor.execute(_BARS_SQL, (start, end - timedelta(days=1)))
        while True:
            rows = cursor.fetchmany(max(10_000, 128 * 1024**2 // 192))
            if not rows:
                break
            for row in rows:
                digest.update(
                    json.dumps(
                        _stable_source_row(dict(row)),
                        ensure_ascii=True,
                        sort_keys=True,
                        separators=(",", ":"),
                        default=str,
                    ).encode("utf-8")
                )
                digest.update(b"\n")
                count += 1
    return count, digest.hexdigest()


def _record_mapping(
    dataset_version: str, market_version: str, manifest_sha256: str | None, relative_root: str,
    *, dated_recovery_review: dict[str, str] | None = None, publish_files: Callable[[], str] | None = None,
) -> None:
    protected = dated_recovery_review is not None
    if (publish_files is not None and not protected) or (manifest_sha256 is None and publish_files is None):
        raise RuntimeError("stock daily publication mapping requires a verified manifest digest")
    with _connect(autocommit=not protected) as connection, connection.cursor() as cursor:
        if protected:
            # Use the ordering taken by stock writers and catalog publication,
            # then keep the trigger-backed market generation fixed until commit.
            cursor.execute("set local lock_timeout = '5s'")
            for lock in ("markethub:stock-fact-publication", "markethub:stock-catalog-publication"):
                cursor.execute("select pg_advisory_xact_lock(hashtext(%s))", (lock,))
            locked = cursor.execute("select audit.lock_stock_catalog_market_data_version() as locked").fetchone()
            if not locked or locked["locked"] is not True:
                raise RuntimeError("stock daily publication could not lock the market generation")
            _require_version_unchanged("dataset", dataset_version, _dataset_state(connection)[2])
            _require_version_unchanged("market data version", market_version, _market_version(connection))
            if _dated_recovery_review(connection) != dated_recovery_review:
                raise RuntimeError("dated stock recovery proof changed during publication")
        cursor.execute(
            "select dataset_version,manifest_sha256,relative_root from audit.dataset_version_publication where dataset_id=%s and market_data_version=%s",
            (DATASET_ID, market_version),
        )
        existing = cursor.fetchone()
        expected = {
            "dataset_version": dataset_version,
            "manifest_sha256": manifest_sha256,
            "relative_root": relative_root,
        }
        if existing is not None and dict(existing) != expected:
            raise RuntimeError(f"market version mapping conflict: {existing}")
        if publish_files is not None:
            written_sha256 = publish_files()
            if manifest_sha256 is not None and written_sha256 != manifest_sha256:
                raise RuntimeError("dated stock daily publication manifest changed during promotion")
            manifest_sha256 = written_sha256
            expected["manifest_sha256"] = manifest_sha256
        cursor.execute(
            "insert into audit.dataset_version_publication(dataset_id,market_data_version,dataset_version,manifest_sha256,relative_root) values(%s,%s,%s,%s,%s) on conflict(dataset_id,market_data_version) do nothing",
            (DATASET_ID, market_version, dataset_version, manifest_sha256, relative_root),
        )
        if protected:
            stored = cursor.execute(
                "select dataset_version,manifest_sha256,relative_root from audit.dataset_version_publication "
                "where dataset_id=%s and market_data_version=%s", (DATASET_ID, market_version),
            ).fetchone()
            if stored is None or dict(stored) != expected:
                raise RuntimeError("committed stock daily publication mapping differs from its manifest")
            online = cursor.execute(
                "update readmodel.dataset_build_state set status='online',updated_at_utc=clock_timestamp() "
                "where dataset_id=%s and dataset_version=%s and coverage_ready and complete and stock_daily_scope=%s",
                (DATASET_ID, dataset_version, STOCK_DAILY_COVERAGE_SCOPE),
            )
            if online.rowcount != 1:
                raise RuntimeError(f"complete coverage state unavailable for publication: {dataset_version}")


def _staged_month(
    staging: Path,
    month_start: date,
    month_end: date,
    dataset_version: str,
) -> tuple[list[dict[str, object]], dict[str, object]] | None:
    """Return one fully written monthly checkpoint, or make it eligible for rewrite."""
    part = staging / f"year={month_start.year:04d}" / f"month={month_start.month:02d}"
    bars_path, coverage_path = part / "bars.parquet", part / "coverage.parquet"
    receipt_path = part / "checkpoint.json"
    if not bars_path.is_file() or not coverage_path.is_file() or not receipt_path.is_file():
        return None
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        bars_rows = int(pq.ParquetFile(bars_path).metadata.num_rows)
        coverage_rows = int(pq.ParquetFile(coverage_path).metadata.num_rows)
    except (OSError, ValueError, pa.ArrowException):
        LOGGER.warning(
            "discarding unreadable stock daily publication checkpoint month=%s staging=%s",
            month_start,
            staging,
        )
        return None
    files = [
        _file_record(staging, bars_path, bars_rows, dataset_version),
        _file_record(staging, coverage_path, coverage_rows, dataset_version),
    ]
    if (
        not isinstance(receipt, dict)
        or receipt.get("market_scope") != STOCK_DAILY_SCOPE
        or receipt.get("source_identity_version") != PARTITION_SOURCE_IDENTITY_VERSION
        or receipt.get("partition_key") != partition_key(month_start, month_end)
        or receipt.get("files") != [item["sha256"] for item in files]
    ):
        return None
    try:
        _verify_parquet_partition(staging, files, month_start, month_end,
                                  receipt.get("source_sha256"), receipt.get("coverage_sha256"))
    except (OSError, RuntimeError, ValueError, pa.ArrowException):
        LOGGER.warning("discarding invalid stock daily Parquet checkpoint month=%s staging=%s", month_start, staging)
        return None
    return files, {
        "source_sha256": receipt.get("source_sha256"),
        "coverage_sha256": receipt.get("coverage_sha256"),
        "start": month_start,
        "end_exclusive": month_end,
        "partition_key": partition_key(month_start, month_end),
        "schema_version": PARTITION_SCHEMA_VERSION,
        "status": "staging",
        "rows": bars_rows,
        "files": files,
    }


def _check_publication_path(export_root: Path, destination: Path) -> None:
    """Check every component below the configured export root before following it."""
    current = export_root
    for part in destination.relative_to(export_root).parts:
        if part == "..":
            raise RuntimeError("stock daily publication escapes export root")
        current = current / part
        if current.is_symlink() or (hasattr(current, "is_junction") and current.is_junction()):
            raise RuntimeError(f"redirected stock daily publication path: {current}")


def _check_staging_layout(staging: Path, first: date, last: date, *, complete: bool = False) -> None:
    """Only promote the requested months. Never follow a redirected staging directory."""
    directories = {""}
    required = set()
    optional = {"publisher-failure.json"} if not complete else set()
    for start, _ in _months(first, last):
        year = f"year={start.year:04d}"
        month = f"{year}/month={start.month:02d}"
        directories.update((year, month))
        required.update((f"{month}/bars.parquet", f"{month}/coverage.parquet"))
        if not complete:
            optional.add(f"{month}/checkpoint.json")
    pending = [(staging, "")]
    found = set()
    while pending:
        path, relative = pending.pop()
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise RuntimeError(f"redirected stock daily staging entry: {path}")
        if relative in directories and path.is_dir():
            for child in path.iterdir():
                pending.append((child, child.relative_to(staging).as_posix()))
        elif (relative in required or relative in optional) and path.is_file():
            found.add(relative)
        else:
            raise RuntimeError(f"unexpected stock daily staging entry: {path}")
    if complete and found != required:
        raise RuntimeError("stock daily staging files do not cover the requested months")


def _resume_staging(
    staging_parent: Path,
    dataset_version: str,
    first: date,
    last: date,
    reviewed_days: set[date],
    scope_id: str,
) -> tuple[Path, dict[date, tuple[list[dict[str, object]], dict[str, object]]]]:
    """Reuse the most complete unfinalized staging directory for this version."""
    candidates: list[
        tuple[Path, dict[date, tuple[list[dict[str, object]], dict[str, object]]]]
    ] = []
    staging_prefix = f"{dataset_version}-{scope_id}-"
    for candidate in staging_parent.glob(f"{staging_prefix}*"):
        try:
            _check_staging_layout(candidate, first, last)
        except (OSError, RuntimeError) as exc:
            LOGGER.warning("skipping incompatible stock daily staging: %s", exc)
            continue
        completed: dict[date, tuple[list[dict[str, object]], dict[str, object]]] = {}
        for month_start, month_end in _months(first, last):
            # Rebuild months carrying an explicitly reviewed recovery scope.
            if any(month_start <= day < month_end for day in reviewed_days):
                continue
            checkpoint = _staged_month(candidate, month_start, month_end, dataset_version)
            if checkpoint is not None:
                completed[month_start] = checkpoint
        candidates.append((candidate, completed))
    if candidates:
        staging, completed = max(
            candidates, key=lambda item: (len(item[1]), item[0].stat().st_mtime_ns)
        )
        LOGGER.info(
            "resuming stock daily Parquet publication dataset_version=%s staging=%s completed_months=%s",
            dataset_version,
            staging,
            len(completed),
        )
        return staging, completed
    staging = staging_parent / f"{staging_prefix}{uuid.uuid4().hex}"
    staging.mkdir()
    return staging, {}


def publish(
    export_root: Path,
    compression: str,
    row_group_target_bytes: int,
    *,
    configured_start: date | None = None,
    start: date | None = None,
    end: date | None = None,
) -> dict[str, object]:
    progress: dict[str, object] = {"phase": "publication_lock", "full": start is None and end is None}
    started = time.monotonic()
    failure_receipt = None
    try:
        with _publication_lock():
            try:
                result = _publish_locked(
                    export_root, compression, row_group_target_bytes, progress=progress,
                    configured_start=configured_start, start=start, end=end,
                )
            except Exception as exc:
                # A later publisher can reuse this staging path as soon as we unlock.
                try:
                    failure_receipt = _write_publish_failure_receipt(progress, exc, started)
                except OSError as receipt_error:
                    progress["receipt_error_type"] = type(receipt_error).__name__
                raise
            progress["phase"] = "release_lock"
            return result
    except Exception as exc:
        LOGGER.error("stock_daily_publish_failure %s", json.dumps({
            **progress, "elapsed_seconds": round(time.monotonic() - started, 3),
            "error_type": type(exc).__name__, "reason": _failure_reason(exc),
            "failure_receipt": str(failure_receipt) if failure_receipt else "",
        }, default=str))
        raise


def _write_publish_failure_receipt(
    progress: dict[str, object], exc: Exception, started: float
) -> Path | None:
    """Persist a resumable staging failure without exposing SQL details."""
    staging_value = progress.get("staging")
    if not isinstance(staging_value, str) or not staging_value:
        return None
    staging = Path(staging_value)
    if (
        staging.is_symlink()
        or (hasattr(staging, "is_junction") and staging.is_junction())
        or not staging.is_dir()
        or (staging / "manifest.json").exists()
    ):
        return None
    receipt = {
        "schema_version": "markethub-stock-daily-publisher-failure-v1",
        "dataset_id": DATASET_ID,
        "dataset_version": str(progress.get("dataset_version", "")),
        "market_data_version": str(progress.get("market_version", "")),
        "phase": str(progress.get("phase", "unknown")),
        "reason": _failure_reason(exc),
        "error_type": type(exc).__name__,
        "message": "publisher operation failed",
        "resumable": True,
        "staging": str(staging),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "recorded_at_utc": datetime.now(UTC),
    }
    target = staging / "publisher-failure.json"
    temporary = staging / f".{target.name}.{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, target)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise
    return target


def _failure_reason(exc: Exception) -> str:
    if isinstance(exc, psycopg.errors.QueryCanceled):
        return "statement_timeout" if "statement timeout" in str(exc).lower() else "query_canceled"
    if isinstance(exc, psycopg.errors.LockNotAvailable):
        return "lock_unavailable"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, RuntimeError) and str(exc).startswith("stock daily Parquet publication lock timeout"):
        return "publication_lock_timeout"
    return "error"


def _verify_reviewed_days(snapshot: psycopg.Connection[Any]) -> set[date]:
    reviewed_days = snapshot.execute(f"""
        with candidate_scopes as materialized (select * from audit.stock_daily_recovery_scope),
        {_REVIEWED_SCOPE_CTES_SQL}
        select trade_date from scopes order by trade_date
    """).fetchall()
    dates = {row["trade_date"] for row in reviewed_days}
    for trade_date in sorted(dates):
        markets = inspect_stock_daily_day(snapshot, trade_date)
        if not markets or any(
            counts["expected"] <= 0 or counts["expected"] != counts["complete"]
            for counts in markets.values()
        ):
            raise RuntimeError(f"reviewed stock daily coverage is incomplete for {trade_date}: {markets}")
    return dates


def _publication_bounds(snapshot: psycopg.Connection[Any]) -> dict[str, date | None]:
    return snapshot.execute(f"""
        select min(trade_date) as first,max(trade_date) as last from fact.stock_daily_1d
        where {_ordinary_a_share_sql('market', 'code')}
    """).fetchone()


def _dated_recovery_review(connection: psycopg.Connection[Any]) -> dict[str, str]:
    try:
        review = connection.execute(
            "select * from audit.stock_daily_formal_publication_review(%s::date)", (DATED_RECOVERY_DATE,),
        ).fetchone()
    except (psycopg.errors.UndefinedFunction, psycopg.errors.UndefinedTable,
            psycopg.errors.UndefinedColumn, psycopg.errors.InsufficientPrivilege) as exc:
        raise RuntimeError("dated stock daily publication requires the recovery proof migration") from exc
    if review is None or not all(
        isinstance(review.get(field), str) and re.fullmatch(r"[0-9a-f]{64}", review[field])
        for field in DATED_RECOVERY_FORMAL_PINS
    ):
        raise RuntimeError(f"dated stock daily publication proof is missing or stale for {DATED_RECOVERY_DATE}")
    return {"trade_date": DATED_RECOVERY_DATE.isoformat(), **{field: review[field] for field in DATED_RECOVERY_FORMAL_PINS}}


def _scoped_reusable_partitions(parent: Path, dataset_version: str) -> list[dict[str, Any]]:
    # Discovery verifies file digests. Also verify each source publication as a
    # whole so a lone scope tag cannot make a mixed manifest eligible for reuse.
    checked: dict[Path, bool] = {}
    reusable = []
    for item in discover_reusable_partitions(parent, dataset_version, market_scope=STOCK_DAILY_SCOPE):
        root = Path(item["root"])
        if root not in checked:
            try:
                _read_published_manifest(root / "manifest.json", root.name)
            except RuntimeError:
                checked[root] = False
            else:
                checked[root] = True
        if checked[root]:
            reusable.append(item)
    return reusable


def _require_available_mapping(snapshot: psycopg.Connection[Any], dataset_version: str, market_version: str) -> None:
    # Market tokens are immutable. An occupied token may still point at the previous scope.
    mapping = snapshot.execute(
        "select dataset_version from audit.dataset_version_publication "
        "where dataset_id=%s and market_data_version=%s",
        (DATASET_ID, market_version),
    ).fetchone()
    if mapping is not None and mapping["dataset_version"] != dataset_version:
        raise RuntimeError("market version already bound to another dataset; advance the market version before publication")


def _publish_locked(
    export_root: Path,
    compression: str,
    row_group_target_bytes: int,
    *,
    progress: dict[str, object] | None = None,
    configured_start: date | None = None,
    start: date | None = None,
    end: date | None = None,
) -> dict[str, object]:
    progress = {} if progress is None else progress
    progress["phase"] = "preflight"
    # Bounded CLI exports never bind the public market token.
    full_publication = start is None and end is None
    if full_publication:
        with _connect() as probe:
            probe.execute("set transaction isolation level repeatable read read only")
            _require_available_mapping(probe, _dataset_state(probe)[2], _market_version(probe))
    progress["phase"] = "coverage"
    coverage_state = ensure_current_stock_daily_coverage()
    if not bool(coverage_state.get("complete", False)):
        raise RuntimeError(f"stock daily coverage is incomplete: {coverage_state}")
    export_root = export_root.resolve()
    parent = export_root / DATASET_ID
    staging_parent = parent / ".staging"
    progress["phase"] = "snapshot"
    with _connect() as snapshot:
        snapshot.execute("set transaction isolation level repeatable read read only")
        _baseline, generation, dataset_version = _dataset_state(snapshot)
        market_version_start = _market_version(snapshot)
        progress.update(dataset_version=dataset_version, market_version=market_version_start)
        if coverage_state.get("dataset_version") != dataset_version:
            raise RuntimeError(
                f"dataset changed after coverage build: coverage={coverage_state.get('dataset_version')} snapshot={dataset_version}"
            )
        bounds = _publication_bounds(snapshot)
        if bounds is None or bounds["first"] is None or bounds["last"] is None:
            raise RuntimeError("stock_daily_1d is empty")
        requested_start = start if start is not None else configured_start
        first = max(bounds["first"], requested_start) if requested_start is not None else bounds["first"]
        last = min(bounds["last"], end) if end is not None else bounds["last"]
        if first > last:
            raise RuntimeError(f"empty publication range: {first}..{last}")
        dated_recovery_review = (
            _dated_recovery_review(snapshot) if full_publication and first <= DATED_RECOVERY_DATE <= last else None
        )
        reviewed_days = _verify_reviewed_days(snapshot)
        if full_publication:
            _require_available_mapping(snapshot, dataset_version, market_version_start)
        scope_id = "full"
        final_root = parent / dataset_version
        if not full_publication:
            range_id = f"{first}_{last}"
            final_root = parent / ".bounded" / dataset_version / range_id / market_version_start
            scope_id = f"bounded-{range_id}-{market_version_start}"
        _check_publication_path(export_root, staging_parent)
        _check_publication_path(export_root, final_root)
        staging_parent.mkdir(parents=True, exist_ok=True)
        final_root.parent.mkdir(parents=True, exist_ok=True)
        if final_root.is_dir():
            progress["phase"] = "verify_existing"
            manifest_path = final_root / "manifest.json"
            existing_manifest = _read_published_manifest(manifest_path, dataset_version)
            if dated_recovery_review is not None and existing_manifest.get("dated_recovery_review") != dated_recovery_review:
                raise RuntimeError("existing stock daily manifest lacks the exact dated recovery proof")
            _verify_existing_publication(snapshot, final_root, existing_manifest, first, last)
            current_dataset, market_version = _current_versions()
            _require_version_unchanged("dataset", dataset_version, current_dataset)
            _require_version_unchanged("market data version", market_version_start, market_version)
            if not full_publication:
                if existing_manifest.get("market_data_version") != market_version:
                    raise RuntimeError(f"bounded manifest market version mismatch: {manifest_path}")
                return existing_manifest
            if dated_recovery_review is not None:
                def rebind() -> str:
                    _rebind_existing_manifest(final_root, existing_manifest, market_version)
                    return _sha256(manifest_path)

                same_market_version = existing_manifest.get("market_data_version") == market_version
                progress["phase"] = "mapping"
                _record_mapping(
                    dataset_version, market_version, _sha256(manifest_path) if same_market_version else None,
                    final_root.relative_to(export_root).as_posix(), dated_recovery_review=dated_recovery_review,
                    publish_files=None if same_market_version else rebind,
                )
                return _read_published_manifest(manifest_path, dataset_version)
            manifest = _rebind_existing_manifest(final_root, existing_manifest, market_version)
            manifest_sha = _sha256(manifest_path)
            progress["phase"] = "mapping"
            _record_mapping(
                dataset_version,
                market_version,
                manifest_sha,
                final_root.relative_to(export_root).as_posix(),
            )
            progress["phase"] = "online"
            mark_stock_daily_publication_online(dataset_version)
            return manifest
        progress["phase"] = "resume"
        staging, completed_months = _resume_staging(
            staging_parent, dataset_version, first, last, reviewed_days, scope_id
        )
        progress.update(staging=str(staging), resumed_months=len(completed_months))
        reusable = _scoped_reusable_partitions(parent, dataset_version)
        files: list[dict[str, object]] = []
        partitions: list[dict[str, object]] = []
        publication_stats = {
            "partitions_discovered": sum(1 for _ in _months(first, last)),
            "partitions_reused": 0,
            "partitions_built": 0,
            "partitions_rejected": 0,
            "partitions_invalidated": 0,
            "bytes_reused": 0,
            "bytes_written": 0,
            "staging_bytes": 0,
        }
        try:
            for month_start, month_end in _months(first, last):
                progress.update(phase="partition", month=month_start.isoformat())
                checkpoint = completed_months.get(month_start)
                source_rows, source_sha = _bars_identity(snapshot, month_start, month_end)
                coverage_records, expected_bars, coverage_sha = _coverage_identity(
                    snapshot, month_start, month_end
                )
                if (
                    checkpoint is not None
                    and source_rows == expected_bars == checkpoint[1]["rows"]
                    and source_sha == checkpoint[1]["source_sha256"]
                    and coverage_sha == checkpoint[1]["coverage_sha256"]
                ):
                    checkpoint_files, _checkpoint_partition = checkpoint
                    files.extend(checkpoint_files)
                    partitions.append(
                        {
                            "start": month_start,
                            "end_exclusive": month_end,
                            "partition_key": partition_key(month_start, month_end),
                            "schema_version": PARTITION_SCHEMA_VERSION,
                            "source_identity_version": PARTITION_SOURCE_IDENTITY_VERSION,
                            "market_scope": STOCK_DAILY_SCOPE,
                            "status": "frozen",
                            "rows": source_rows,
                            "source_sha256": source_sha,
                            "coverage_sha256": coverage_sha,
                            "source_generation": generation,
                            "source_lineage": {
                                "provider": "MarketHub",
                                "dataset": "fact.stock_daily_1d",
                                "generation": generation,
                                "market_data_version": market_version_start,
                            },
                            "frozen_at_utc": datetime.now(UTC),
                            "files": checkpoint_files,
                            "action": "resume_staging",
                        }
                    )
                    publication_stats["partitions_reused"] += 1
                    publication_stats["bytes_reused"] += sum(
                        int(item.get("bytes", 0)) for item in checkpoint_files
                    )
                    continue
                part = staging / f"year={month_start.year:04d}" / f"month={month_start.month:02d}"
                coverage_rows = len(coverage_records)
                decision = plan_partition(
                    partition_key_value=partition_key(month_start, month_end),
                    source_sha256=source_sha,
                    coverage_sha256=coverage_sha,
                    rows=source_rows,
                    candidates=reusable,
                    source_generation=generation,
                )
                if decision.action == "fail_closed":
                    raise RuntimeError(
                        f"frozen stock daily partition changed: {decision.partition_key}; {decision.reason}"
                    )
                part.mkdir(parents=True, exist_ok=True)
                receipt_path = part / "checkpoint.json"
                receipt_path.unlink(missing_ok=True)
                # A rejected checkpoint may have reused hardlinks. Detach them before writing.
                if decision.action != "reuse":
                    (part / "bars.parquet").unlink(missing_ok=True)
                    (part / "coverage.parquet").unlink(missing_ok=True)
                if decision.action == "reuse":
                    candidate = decision.source or {}
                    # Validate the destination month before creating or replacing any links.
                    _require_partition_files(candidate.get("files"), month_start)
                    source_root = Path(str(candidate["root"]))
                    reused_files = materialize_reused_partition(
                        source_root=source_root,
                        target_root=staging,
                        source_files=candidate.get("files", []),
                    )
                    partition_files = []
                    for item in reused_files:
                        record = _file_record(
                            staging,
                            staging / str(item["path"]),
                            int(item.get("rows", 0)),
                            dataset_version,
                        )
                        record.update(
                            {
                                key: item[key]
                                for key in ("storage_mode", "source_path")
                                if key in item
                            }
                        )
                        partition_files.append(record)
                    bars_rows = source_rows
                    partition_source_generation = int(
                        candidate.get("source_generation", generation)
                    )
                    partition_frozen_at = candidate.get("frozen_at_utc", datetime.now(UTC))
                    publication_stats["partitions_reused"] += 1
                    publication_stats["bytes_reused"] += sum(
                        int(item["bytes"]) for item in partition_files
                    )
                    LOGGER.info(
                        "reusing frozen stock daily partition dataset_version=%s month=%s source=%s",
                        dataset_version,
                        month_start,
                        source_root,
                    )
                else:
                    coverage_path = part / "coverage.parquet"
                    coverage_rows_written, expected_from_write, written_coverage_sha = _coverage(
                        snapshot, coverage_path, month_start, month_end, compression
                    )
                    if (
                        coverage_rows_written != coverage_rows
                        or expected_from_write != expected_bars
                        or written_coverage_sha != coverage_sha
                    ):
                        raise RuntimeError(
                            f"coverage identity changed during publish: {month_start}"
                        )
                    bars_path = part / "bars.parquet"
                    bars_rows, written_source_sha = _write_bars(
                        snapshot,
                        bars_path,
                        month_start,
                        month_end,
                        compression,
                        row_group_target_bytes,
                    )
                    if (
                        bars_rows != expected_bars
                        or bars_rows != source_rows
                        or written_source_sha != source_sha
                    ):
                        raise RuntimeError(
                            f"bars/coverage mismatch {month_start}: bars={bars_rows} expected={expected_bars}"
                        )
                    partition_files = [
                        _file_record(staging, bars_path, bars_rows, dataset_version),
                        _file_record(staging, coverage_path, coverage_rows, dataset_version),
                    ]
                    partition_source_generation = generation
                    partition_frozen_at = datetime.now(UTC)
                    publication_stats["partitions_built"] += 1
                    publication_stats["bytes_written"] += sum(
                        int(item["bytes"]) for item in partition_files
                    )
                _verify_parquet_partition(staging, partition_files, month_start, month_end, source_sha, coverage_sha)
                receipt_path.write_text(
                    json.dumps({
                        "market_scope": STOCK_DAILY_SCOPE,
                        "source_identity_version": PARTITION_SOURCE_IDENTITY_VERSION,
                        "partition_key": partition_key(month_start, month_end),
                        "source_sha256": source_sha,
                        "coverage_sha256": coverage_sha,
                        "files": [item["sha256"] for item in partition_files],
                    }),
                    encoding="utf-8",
                )
                files.extend(partition_files)
                partitions.append(
                    {
                        "start": month_start,
                        "end_exclusive": month_end,
                        "partition_key": partition_key(month_start, month_end),
                        "schema_version": PARTITION_SCHEMA_VERSION,
                        "source_identity_version": PARTITION_SOURCE_IDENTITY_VERSION,
                        "market_scope": STOCK_DAILY_SCOPE,
                        "status": "frozen",
                        "rows": bars_rows,
                        "source_sha256": source_sha,
                        "coverage_sha256": coverage_sha,
                        "source_generation": partition_source_generation,
                        "source_lineage": {
                            "provider": "MarketHub",
                            "dataset": "fact.stock_daily_1d",
                            "generation": partition_source_generation,
                            "market_data_version": market_version_start,
                        },
                        "frozen_at_utc": partition_frozen_at,
                        "files": partition_files,
                        "action": decision.action,
                    }
                )
                LOGGER.info(
                    "stock daily Parquet publication checkpoint dataset_version=%s month=%s rows=%s",
                    dataset_version,
                    month_start,
                    bars_rows,
                )
            progress["phase"] = "recheck_versions"
            snapshot.rollback()
            with _connect() as current:
                current.execute("set transaction isolation level repeatable read read only")
                _end_baseline, _end_generation, end_version = _dataset_state(current)
                market_version = _market_version(current)
                current.rollback()
            _require_version_unchanged("dataset", dataset_version, end_version)
            _require_version_unchanged("market data version", market_version_start, market_version)
            publication_stats["staging_bytes"] = sum(int(item["bytes"]) for item in files)
            progress["phase"] = "manifest"
            manifest = {
                "schema_version": SCHEMA_VERSION,
                "market_scope": STOCK_DAILY_SCOPE,
                "dataset_id": DATASET_ID,
                "dataset_version": dataset_version,
                "market_data_version": market_version,
                "range": {"start": first, "end": last},
                "compression": compression,
                "row_group_target_bytes": row_group_target_bytes,
                "partitions": partitions,
                "files": files,
                "published_at_utc": datetime.now(UTC),
                "publication_stats": publication_stats,
            }
            if dated_recovery_review is not None:
                manifest["dated_recovery_review"] = dated_recovery_review
            if not full_publication:
                manifest["relative_root"] = final_root.relative_to(export_root).as_posix()
                for item in files:
                    item.pop("url", None)
            _check_staging_layout(staging, first, last)
            failure = staging / "publisher-failure.json"
            if failure.exists():
                # Keep the prior failure evidence outside the immutable export.
                archive = staging_parent / f"failure-{uuid.uuid4().hex}"
                archive.mkdir()
                os.replace(failure, archive / failure.name)
            for partition_start, _ in _months(first, last):
                month_root = staging / f"year={partition_start.year:04d}" / f"month={partition_start.month:02d}"
                (month_root / "checkpoint.json").unlink(missing_ok=True)
            _check_staging_layout(staging, first, last, complete=True)
            manifest_path = staging / "manifest.json"
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2, default=str) + "\n",
                encoding="utf-8",
            )
            manifest_sha = _sha256(manifest_path)
            if dated_recovery_review is not None:
                def promote() -> str:
                    progress["phase"] = "promote"
                    os.replace(staging, final_root)
                    progress["phase"] = "mapping"
                    return _sha256(final_root / "manifest.json")

                progress["phase"] = "mapping"
                _record_mapping(
                    dataset_version, market_version, manifest_sha, final_root.relative_to(export_root).as_posix(),
                    dated_recovery_review=dated_recovery_review, publish_files=promote,
                )
                return manifest
            progress["phase"] = "promote"
            os.replace(staging, final_root)
            if not full_publication:
                return manifest
            progress["phase"] = "mapping"
            _record_mapping(
                dataset_version,
                market_version,
                manifest_sha,
                final_root.relative_to(export_root).as_posix(),
            )
            progress["phase"] = "online"
            mark_stock_daily_publication_online(dataset_version)
            return manifest
        except BaseException:
            # Only directories without a final manifest enter _resume_staging.
            if staging.is_dir() and not (staging / "manifest.json").exists():
                LOGGER.error(
                    "stock daily Parquet publication retained resumable staging dataset_version=%s staging=%s",
                    dataset_version, staging,
                )
            raise


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Publish immutable versioned stock_daily_1d Parquet"
    )
    parser.add_argument(
        "--export-root",
        type=Path,
        default=Path(os.getenv("MARKETHUB_EXPORT_ROOT", "/data/MarketHub2/exports")),
    )
    parser.add_argument("--compression", choices=("zstd", "snappy"), default="zstd")
    parser.add_argument("--row-group-mib", type=int, choices=(64, 128), default=128)
    parser.add_argument(
        "--start",
        help="Start of a bounded local export. Only full exports are published to the API.",
        type=date.fromisoformat,
    )
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    args = parser.parse_args()
    configured_start = None
    if args.start is None:
        value = os.getenv("MARKETHUB_STOCK_DAILY_EXPORT_START")
        if value:
            try:
                configured_start = date.fromisoformat(value)
            except ValueError:
                parser.error(f"invalid MARKETHUB_STOCK_DAILY_EXPORT_START date: {value!r}")
    manifest = publish(
        args.export_root,
        args.compression,
        args.row_group_mib * 1024**2,
        configured_start=configured_start,
        start=args.start,
        end=args.end,
    )
    print(json.dumps(manifest, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
