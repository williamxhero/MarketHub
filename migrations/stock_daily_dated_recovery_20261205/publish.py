"""Verify a dated export receipt before executing its pinned implementation."""

from __future__ import annotations

import argparse
from datetime import date
from hashlib import sha256
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import sys
from types import ModuleType

import psycopg
from psycopg.rows import dict_row, tuple_row
from quotemux.infra.db import config


SHA256 = re.compile(r"[a-f0-9]{64}")
RUNTIME_STATE = "_markethub_dated_export_runtime"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def _local_endpoint(value: str, *, address: bool = False) -> bool:
    if not value or "," in value or "[" in value or "]" in value:
        return False
    if not address and value.startswith("/"):
        return os.path.isabs(value)
    try:
        return ip_address(value).is_loopback
    except ValueError:
        return False


def _require_local_rehearsal_target(database: str) -> None:
    require(not (os.getenv("PGSERVICE") or os.getenv("PGSERVICEFILE")),
            "dated publication cannot use libpq service configuration")
    require(database.endswith("_rehearsal"), "ordinary publication requires a local database named *_rehearsal")
    host = str(config.DB_HOST or "")
    hostaddr = os.getenv("PGHOSTADDR", "")
    require(host or hostaddr, "dated publication requires an explicit loopback host or local socket")
    require(not host or _local_endpoint(host),
            "ordinary publication requires an explicit loopback host or local socket")
    require(not hostaddr or _local_endpoint(hostaddr, address=True),
            "dated publication hostaddr must be a loopback IP address")
    require(not (host.startswith("/") and hostaddr),
            "dated publication cannot combine a local socket with hostaddr")


def _canonical_sha256(value: object) -> str:
    canonical = json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
                           allow_nan=False).encode("ascii")
    return sha256(canonical).hexdigest()


def _read_dated_receipt(pin: str, day: date, database: str) -> tuple[dict, psycopg.Connection, dict[str, bytes], dict[str, str]]:
    require(database == config.DB_NAME,
            f"configured database does not match the expected database: {config.DB_NAME}")
    _require_local_rehearsal_target(database)
    connection = psycopg.connect(
        host=config.DB_HOST, port=config.DB_PORT, dbname=config.DB_NAME,
        user=config.DB_USER, password=config.DB_PASSWORD,
        connect_timeout=config.DB_CONNECT_TIMEOUT, row_factory=dict_row, autocommit=True,
    )
    try:
        with connection.cursor(row_factory=tuple_row) as cursor:
            current_database, address = cursor.execute(
                "select pg_catalog.current_database(), pg_catalog.host(pg_catalog.inet_server_addr())"
            ).fetchone()
            require(current_database == database,
                    f"connected to a different database: {current_database}")
            require(current_database.endswith("_rehearsal") and
                    (address is None or ip_address(address).is_loopback),
                    "ordinary publication requires a local database named *_rehearsal")
            row = cursor.execute(
                "select receipt from audit.stock_catalog_v2_rehearsal where receipt_sha256 = %s", (pin,)
            ).fetchone()
        require(row is not None and isinstance(row[0], dict), "the pinned dated catalog receipt is not staged")
        receipt = row[0]
        require(_canonical_sha256(receipt) == pin,
                "the staged catalog receipt differs from its pinned SHA-256")
        require(receipt.get("target_trade_date") == day.isoformat(),
                "the staged catalog receipt belongs to a different trade date")
        release = receipt.get("release")
        required = {
            "ordinary_preflight_sha256", "ordinary_recovery_sha256", "ordinary_export_sha256",
            "lifecycle_reviewer_sha256",
        }
        require(isinstance(release, dict) and all(
            isinstance(release.get(field), str) and SHA256.fullmatch(release[field]) for field in required
        ), "the staged catalog receipt lacks approved ordinary runtime module digests")

        directory = Path(__file__).resolve().parent
        paths = {
            "preflight.py": (directory / "preflight.py", "ordinary_preflight_sha256"),
            "recover.py": (directory / "recover.py", "ordinary_recovery_sha256"),
            "publish_impl.py": (directory / "publish_impl.py", "ordinary_export_sha256"),
            "lifecycle_review.py": (
                directory.parent / "stock_catalog_authority_v2" / "lifecycle_review.py",
                "lifecycle_reviewer_sha256",
            ),
        }
        sources: dict[str, bytes] = {}
        member_sha256: dict[str, str] = {}
        for name, (path, field) in paths.items():
            source = path.read_bytes()
            observed = sha256(source).hexdigest()
            require(observed == release[field],
                    f"running ordinary export member differs from the approved release: {name}")
            sources[name] = source
            member_sha256[name] = observed
        return receipt, connection, sources, member_sha256
    except BaseException:
        connection.close()
        raise


def _load_verified_module(name: str, path: Path, source: bytes) -> ModuleType:
    module = ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    exec(compile(source, str(path), "exec", dont_inherit=True), module.__dict__)
    return module


def _execute_implementation(source: bytes, path: Path, runtime_state: ModuleType | None) -> None:
    namespace = {"__name__": "__main__", "__file__": str(path), "__package__": None}
    if runtime_state is not None:
        sys.modules[RUNTIME_STATE] = runtime_state
    exec(compile(source, str(path), "exec", dont_inherit=True), namespace)


def _execute_ordinary_export() -> None:
    implementation = Path(__file__).with_name("publish_impl.py")
    _execute_implementation(implementation.read_bytes(), implementation, None)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trade-date")
    for argument in ("reference", "notices", "facts"):
        parser.add_argument("--" + argument, type=Path)
        parser.add_argument("--" + argument + "-sha256")
    parser.add_argument("--expect-database")
    parser.add_argument("--output-root", type=Path)
    parser.add_argument("--dated-catalog-receipt-sha256")
    parser.add_argument("--ordinary-facts", type=Path)
    parser.add_argument("--ordinary-facts-sha256")
    args, _ = parser.parse_known_args()
    dated = args.dated_catalog_receipt_sha256
    if dated is None:
        _execute_ordinary_export()
        return 0

    try:
        require(args.expect_database is not None, "--expect-database is required")
        require(SHA256.fullmatch(dated) is not None, "invalid dated catalog receipt SHA-256")
        require(args.trade_date is not None, "--trade-date is required")
        day = date.fromisoformat(args.trade_date)
        receipt, connection, sources, member_sha256 = _read_dated_receipt(
            dated, day, args.expect_database
        )
        directory = Path(__file__).resolve().parent
        reviewer_path = directory.parent / "stock_catalog_authority_v2" / "lifecycle_review.py"
        implementation_path = directory / "publish_impl.py"
        try:
            _load_verified_module("preflight", directory / "preflight.py", sources["preflight.py"])
            _load_verified_module("recover", directory / "recover.py", sources["recover.py"])
            _load_verified_module("lifecycle_review", reviewer_path, sources["lifecycle_review.py"])
            runtime_state = ModuleType(RUNTIME_STATE)
            runtime_state.connection = connection
            runtime_state.receipt = receipt
            runtime_state.member_sha256 = member_sha256
            _execute_implementation(sources["publish_impl.py"], implementation_path, runtime_state)
        finally:
            connection.close()
    except (ImportError, RuntimeError, OSError, TypeError, KeyError, ValueError, psycopg.Error) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
