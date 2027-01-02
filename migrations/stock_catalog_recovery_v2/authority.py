"""Offline validation and read-only rehearsal of scoped exchange authority.

This command never captures providers, migrates schema, freezes inputs, applies
reference updates, or publishes a global catalog. Supply original capture JSON
or a frozen v2 bundle. The v1 recovery command remains its own entrypoint.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from pathlib import Path

import psycopg

NO_GO_EXIT = 20
FORMAT_VERSION = "markethub-stock-authority-bundle-v2"
CAPTURE_FORMAT = "exchange-official-stock-authority-capture-v1"


class NoGo(ValueError):
    """The operator input cannot authorize scoped authority work."""


def _exchanges(values: object) -> tuple[str, ...]:
    if (
        not isinstance(values, (list, tuple)) or not values
        or any(not isinstance(value, str) or value not in {"SHSE", "SZSE"} for value in values)
        or len(set(values)) != len(values)
    ):
        raise NoGo("scope requires explicit unique SHSE/SZSE exchanges; global/BSE is unsupported")
    return tuple(sorted(values))


def _completed_day(value: object) -> date:
    if type(value) is date:
        return value
    try:
        parsed = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.isoformat() != value:
        raise NoGo("required-fresh-through must be a canonical completed trading date")
    return parsed


def validate_authority_bundle(
    payload: object, *, exchanges: Sequence[str], required_fresh_through: date | str
) -> object:
    """Replay native semantics before binding/loading neutral scoped authority.

    The required completed trading day is supplied by the operator. It never
    changes the original observation time; core rejects a day after that attempt.
    This is scoped evidence only and does not authorize whole-market freshness.
    """
    requested = _exchanges(exchanges)
    required = _completed_day(required_fresh_through)
    if not isinstance(payload, Mapping):
        raise NoGo("authority bundle must be an object")
    version = payload.get("format_version")
    if version in (None, "markethub-stock-authority-bundle-v1"):
        raise NoGo("v1 global authority requires the original stock_catalog_recovery_v1_20260910 entrypoint")
    if version not in (CAPTURE_FORMAT, FORMAT_VERSION):
        raise NoGo("unsupported authority bundle format version")
    capture = payload if version == CAPTURE_FORMAT else payload.get("capture")
    if not isinstance(capture, dict):
        raise NoGo("v2 bundle must embed the unchanged original capture")
    scope = capture.get("scope")
    if not isinstance(scope, dict) or scope.get("exchanges") != list(requested):
        raise NoGo("capture scope differs from explicit requested exchanges")
    from quotemux_packages.exchange_official import validate_authority_capture
    from quotemux.stock_reference_authority import StockAuthorityInputError
    from quotemux_packages.exchange_official import ExchangeCaptureError

    try:
        validated_capture = validate_authority_capture(capture)
        if version == CAPTURE_FORMAT:
            from quotemux.stock_reference_authority_v2 import prepare_exchange_stock_authority_input

            return prepare_exchange_stock_authority_input(
                validated_capture, fresh_through=required, required_fresh_through=required
            )
        from quotemux.stock_reference_authority_v2 import load_exchange_stock_authority_input

        return load_exchange_stock_authority_input(payload, required_fresh_through=required)
    except (ExchangeCaptureError, StockAuthorityInputError) as exc:
        raise NoGo(str(exc)) from exc


def _evidence(authority: object, *, mode: str) -> dict[str, object]:
    bundle = authority.to_payload()
    return {
        "decision": "scoped-valid", "mode": mode, "provider": authority.provider,
        "scope": authority.scope.to_payload(), "fresh_through": authority.fresh_through.isoformat(),
        "input_id": authority.input_id, "content_sha256": authority.content_sha256,
        "bundle_sha256": bundle["bundle_sha256"], "item_count": len(authority.items),
        "original_capture_sha256": bundle["capture"]["capture_sha256"],
        "global_catalog_authorized": False, "mutation_performed": False,
        "bundle": bundle,
    }


def dry_run_authority_bundle(
    payload: object, *, exchanges: Sequence[str], required_fresh_through: date | str,
    connection_factory: Callable[[], object], run_key: str = "",
) -> dict[str, object]:
    """Read the effective scoped plan without freezing, DDL, or publication."""
    if not callable(connection_factory):
        raise NoGo("dry-run requires an explicit database connection_factory")
    authority = validate_authority_bundle(
        payload, exchanges=exchanges, required_fresh_through=required_fresh_through
    )
    from quotemux.stock_reference_authority import StockAuthorityInputError, StockReferenceMigrationError
    from quotemux.stock_reference_authority_v2 import reconcile_exchange_stock_authority_input

    try:
        reconciliation = reconcile_exchange_stock_authority_input(
            authority, connection_factory=connection_factory, run_key=run_key, dry_run=True
        )
    except (StockAuthorityInputError, StockReferenceMigrationError) as exc:
        raise NoGo(str(exc)) from exc
    return _evidence(authority, mode="dry-run") | {
        "decision": "scoped-dry-run-accepted" if reconciliation.accepted else "scoped-dry-run-rejected",
        "reconciliation": reconciliation.to_payload(),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("validate", "dry-run"):
        command = actions.add_parser(name)
        command.add_argument("--bundle", type=Path, required=True)
        command.add_argument("--exchanges", nargs="+", required=True)
        command.add_argument("--required-fresh-through", required=True)
        if name == "dry-run":
            command.add_argument("--database-dsn", default="")
            command.add_argument("--run-key", default="")
    return parser


def main(
    argv: list[str] | None = None, *, connection_factory: Callable[[], object] | None = None
) -> int:
    args = _parser().parse_args(argv)
    owned_connections = []
    try:
        _exchanges(args.exchanges)
        _completed_day(args.required_fresh_through)
        if args.action == "dry-run" and connection_factory is None and not args.database_dsn:
            raise NoGo("dry-run requires an explicit database DSN or connection_factory")
        payload = json.loads(args.bundle.read_text(encoding="utf-8"))
        if args.action == "validate":
            authority = validate_authority_bundle(
                payload, exchanges=args.exchanges, required_fresh_through=args.required_fresh_through
            )
            result = _evidence(authority, mode="validate")
        else:
            if connection_factory is None:
                def connection_factory():
                    connection = psycopg.connect(
                        args.database_dsn, connect_timeout=10,
                        application_name="markethub-scoped-authority-read-only-dry-run",
                        options="-c default_transaction_read_only=on",
                    )
                    owned_connections.append(connection)
                    return connection
            result = dry_run_authority_bundle(
                payload, exchanges=args.exchanges, required_fresh_through=args.required_fresh_through,
                connection_factory=connection_factory, run_key=args.run_key,
            )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False))
        return NO_GO_EXIT if result["decision"] == "scoped-dry-run-rejected" else 0
    except (NoGo, OSError, ValueError, psycopg.Error) as exc:
        print(json.dumps({"decision": "no-go", "mode": args.action, "reason": str(exc),
                          "mutation_performed": False}, ensure_ascii=False, sort_keys=True))
        return NO_GO_EXIT
    finally:
        for connection in owned_connections:
            connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
