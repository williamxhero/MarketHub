"""Structural validation and authenticated read-only derived SHSE rehearsal.

No provider capture, migration, deployment, global publication or write admission.
There is no caller required-day override and no implicit production connection.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
import json
from pathlib import Path
from typing import Any
import psycopg

from services.stock_reference_derived_shse import (
    ControlledOperatorInputs, NoGo, apply_authority_bundle,
    dry_run_authority_bundle, validate_authority_bundle,
)

NO_GO_EXIT = 20


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    for mode in ('validate', 'dry-run'):
        command = actions.add_parser(mode)
        command.add_argument('--bundle', type=Path, required=True)
        if mode == 'dry-run':
            command.add_argument('--operator-config', type=Path, required=True)
            command.add_argument('--database-dsn', default='')
            command.add_argument('--run-key', default='')
    for mode in ('freeze', 'apply', 'replay'):
        actions.add_parser(mode, help='unavailable until trusted maintenance orchestration is installed')
    return parser


def _operator(path: Path) -> ControlledOperatorInputs:
    value = json.loads(path.read_text(encoding='utf-8'))
    if type(value) is not dict or set(value) != {'artifact_root', 'artifact_files', 'installed_manifest', 'installed_manifest_sha256'}:
        raise NoGo('trusted operator config requires exact artifact and installed manifest bindings', code='operator-config-invalid')
    if type(value['artifact_files']) is not dict:
        raise NoGo('explicit hash-to-controlled-relative-file map required', code='operator-config-invalid')
    if any(type(value[key]) is not str for key in ('artifact_root','installed_manifest','installed_manifest_sha256')) or any(type(key) is not str or type(relative) is not str for key,relative in value['artifact_files'].items()):
        raise NoGo('operator paths and hash bindings must be explicit strings', code='operator-config-invalid')
    if not Path(value['artifact_root']).is_absolute() or not Path(value['installed_manifest']).is_absolute():
        raise NoGo('absolute trusted operator roots and manifest path required', code='operator-config-invalid')
    return ControlledOperatorInputs(Path(value['artifact_root']), value['artifact_files'],
                                    Path(value['installed_manifest']), value['installed_manifest_sha256'])


def main(argv: list[str] | None = None, *, connection_factory: Callable[[], Any] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        # Refuse before reading source/configuration or constructing a DB client.
        if args.action in ('freeze', 'apply', 'replay'):
            apply_authority_bundle()
        payload = json.loads(args.bundle.read_text(encoding='utf-8'))
        if args.action == 'validate':
            result = validate_authority_bundle(payload)
        else:
            operator = _operator(args.operator_config)
            if connection_factory is None:
                if not args.database_dsn:
                    raise NoGo('dry-run requires an explicit database DSN or connection factory', code='database-unbound')
                def connection_factory():
                    return psycopg.connect(args.database_dsn, connect_timeout=10,
                        application_name='markethub-derived-shse-read-only-rehearsal',
                        options='-c default_transaction_read_only=on')
            result = dry_run_authority_bundle(payload, connection_factory=connection_factory, operator=operator, run_key=args.run_key)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False))
        return 0
    except (NoGo, OSError, ValueError, psycopg.Error) as exc:
        print(json.dumps({'decision': 'no-go', 'mode': args.action, 'reason': str(exc),
            'failure_code': getattr(exc, 'code', 'invalid-input'), 'qualified': False,
            'global_catalog_authorized': False, 'mutation_performed': False}, ensure_ascii=False, sort_keys=True))
        return NO_GO_EXIT


if __name__ == '__main__':
    raise SystemExit(main())
