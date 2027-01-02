"""Finite derived SHSE host boundary. Source JSON never grants authentication.

Structural validation is disconnected. Authenticated rehearsal owns one read-only
snapshot. Writes remain unavailable without separately installed maintenance
orchestration; this module neither infers a DSN nor broadens global publication.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

FORMAT_VERSION = 'markethub-stock-authority-bundle-derived-shse-v1'
PROVIDER = 'derived_stock_reference'
CONTRACT_VERSION = 'derived-shse-accepted-history-v1'
CALENDAR_POLICY_VERSION = 'markethub-shse-completed-trading-day-v1'
DERIVED_SCHEMA_VERSION = 'derived-shse-shared-schema-v1'
SCOPE = {'exchanges': ['SHSE'], 'security_type': 'A_SHARE', 'lifecycle': ['L', 'P', 'D']}


class NoGo(ValueError):
    """Evidence or installed authority is insufficient for this operation."""

    def __init__(self, message: str, *, code: str = 'evidence-invalid'):
        super().__init__(message)
        self.code = code


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _hash(value: object) -> str:
    return sha256(_canonical(value)).hexdigest()


def validate_authority_bundle(payload: object) -> dict[str, object]:
    """Check exact structural integrity without authenticating any source."""
    if not isinstance(payload, Mapping):
        raise NoGo('authority bundle must be an object')
    from quotemux.stock_reference_authority_derived_shse import load_derived_shse_stock_authority_input
    from quotemux.stock_reference_authority import StockAuthorityInputError
    try:
        value = load_derived_shse_stock_authority_input(payload, required_membership_fresh_through=payload.get('membership_fresh_through'))
    except (ValueError, StockAuthorityInputError) as exc:
        raise NoGo(str(exc)) from exc
    return {'decision': 'structurally-valid', 'qualified': False, 'mode': 'validate',
            'input_id': value.input_id, 'content_sha256': value.content_sha256,
            'bundle_sha256': value.bundle_sha256, 'scope': dict(SCOPE),
            'membership_fresh_through': value.membership_fresh_through.isoformat(),
            'fresh_through': value.fresh_through.isoformat(),
            'parent_authenticated': False, 'installed_release_verified': False,
            'global_catalog_authorized': False, 'mutation_performed': False}


@dataclass(frozen=True)
class ControlledOperatorInputs:
    """Trusted configuration supplied by host orchestration, never bundle JSON.

    This finite file boundary grants no parent acceptance or write permission.
    The expected manifest digest must come from trusted release configuration.
    """
    artifact_root: Path
    artifact_files: Mapping[str, str]
    installed_manifest: Path
    installed_manifest_sha256: str


def _require(condition: bool, message: str, code: str) -> None:
    if not condition:
        raise NoGo(message, code=code)


def _utc(value: object) -> str:
    if type(value) is str:
        value = datetime.fromisoformat(value)
    _require(isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None,
             'an explicit timezone-aware clock is required', 'clock-invalid')
    return value.astimezone(UTC).isoformat()


def _day(value: object) -> date:
    if type(value) is date:
        return value
    _require(type(value) is str, 'canonical calendar date required', 'calendar-invalid')
    parsed = date.fromisoformat(value)
    _require(parsed.isoformat() == value, 'canonical calendar date required', 'calendar-invalid')
    return parsed


def _contained(root: Path, relative: object) -> Path:
    _require(type(relative) is str and relative and not Path(relative).is_absolute(),
             'controlled file must have an explicit relative path', 'artifact-boundary-invalid')
    resolved_root = root.resolve(strict=True)
    resolved = (resolved_root / relative).resolve(strict=True)
    _require(resolved.is_relative_to(resolved_root) and resolved.is_file(),
             'controlled file escapes the trusted artifact boundary', 'artifact-boundary-invalid')
    return resolved


def _verified_bytes(operator: ControlledOperatorInputs) -> dict[str, bytes]:
    from quotemux_packages.derived_stock_reference.contracts import SUPPLIED_SHA256S
    _require(set(operator.artifact_files) == SUPPLIED_SHA256S,
             'exact five hash-bound child artifacts required', 'child-artifact-set-invalid')
    result = {}
    for digest, relative in sorted(operator.artifact_files.items()):
        raw = _contained(operator.artifact_root, relative).read_bytes()
        _require(sha256(raw).hexdigest() == digest, 'controlled child bytes changed', 'child-artifact-hash-mismatch')
        result[digest] = raw
    return result


def verify_installed_release(operator: ControlledOperatorInputs) -> dict[str, object]:
    """Verify trusted manifest bytes, actual release artifacts and imported files.

    A version label, caller source mapping or archive hash alone is insufficient.
    The finite manifest is an installation input, not a general artifact store.
    """
    _require(type(operator) is ControlledOperatorInputs,
             'trusted operator configuration required', 'installed-release-unbound')
    _require(re.fullmatch('[0-9a-f]{64}', operator.installed_manifest_sha256 or '') is not None,
             'installed manifest identity is not bound', 'installed-release-unbound')
    raw = operator.installed_manifest.resolve(strict=True).read_bytes()
    _require(sha256(raw).hexdigest() == operator.installed_manifest_sha256,
             'installed release manifest changed', 'installed-release-drift')
    manifest = json.loads(raw)
    _require(type(manifest) is dict and set(manifest) == {'format_version', 'components'}
             and manifest['format_version'] == 'markethub-derived-shse-installed-release-v1',
             'unsupported installed release manifest', 'installed-release-unbound')
    modules = {'host': ('services.stock_reference_derived_shse',),
               'quotemux_core': ('quotemux.stock_reference_authority_derived_shse',
                                 'quotemux.stock_reference_authority_derived_shse_schema'),
               'derived_source_package': ('quotemux_packages.derived_stock_reference',
                                          'quotemux_packages.derived_stock_reference.contracts',
                                          'quotemux_packages.derived_stock_reference.source',
                                          'quotemux_packages.derived_stock_reference.validation',
                                          'quotemux_packages.exchange_official',
                                          'quotemux_packages.exchange_official.contracts',
                                          'quotemux_packages.exchange_official.source',
                                          'quotemux_packages.exchange_official.validation')}
    components = manifest['components']
    _require(type(components) is dict and set(components) == set(modules),
             'all three installed component identities are required', 'installed-release-unbound')
    release = {}
    for role, module_names in modules.items():
        entry = components[role]
        _require(type(entry) is dict and set(entry) == {'release_id', 'artifact_sha256', 'install_root', 'artifact_file', 'files'},
                 'incomplete installed component binding', 'installed-release-unbound')
        release_id, digest = entry['release_id'], entry['artifact_sha256']
        _require(type(release_id) is str and re.fullmatch(r'(?:git:[0-9a-f]{40}|sha256:[0-9a-f]{64}|build:[0-9a-f]{64})', release_id) is not None
                 and type(digest) is str and re.fullmatch('[0-9a-f]{64}', digest) is not None,
                 'immutable build identity and artifact hash required', 'installed-release-unbound')
        install_root = Path(entry['install_root']).resolve(strict=True)
        artifact = _contained(install_root, entry['artifact_file'])
        _require(sha256(artifact.read_bytes()).hexdigest() == digest,
                 'actual installed release artifact changed', 'installed-release-drift')
        files = entry['files']
        _require(type(files) is dict and bool(files), 'installed file manifest required', 'installed-release-unbound')
        verified_files = set()
        for relative, file_digest in files.items():
            actual = _contained(install_root, relative)
            _require(type(file_digest) is str and re.fullmatch('[0-9a-f]{64}', file_digest) is not None
                     and sha256(actual.read_bytes()).hexdigest() == file_digest,
                     'actual installed code differs from release manifest', 'installed-release-drift')
            verified_files.add(actual)
        for module_name in module_names:
            spec = importlib.util.find_spec(module_name)
            _require(spec is not None and spec.origin is not None and Path(spec.origin).resolve(strict=True) in verified_files,
                     'executing module is not bound to the installed release manifest', 'installed-release-unbound')
        release[role] = {'release_id': release_id, 'artifact_sha256': digest}
    return release


def _calendar(cursor: Any, evaluated_at: object) -> dict[str, object]:
    evaluated_utc = _utc(evaluated_at)
    local = datetime.fromisoformat(evaluated_utc).astimezone(ZoneInfo('Asia/Shanghai'))
    cutoff = local.date() if local.time() >= time(15, 30) else local.date() - timedelta(days=1)
    cursor.execute("""select exchange::text as exchange, trade_date::text as trade_date, is_open
        from ref.trade_calendar where exchange in ('SSE', 'SHSE') and trade_date <= %s::date
        order by trade_date desc, exchange asc""", (cutoff.isoformat(),))
    groups: dict[date, dict[str, bool]] = {}
    for row in cursor.fetchall():
        day, alias, opened = _day(row['trade_date']), row['exchange'], row['is_open']
        _require(alias in ('SSE', 'SHSE') and day <= cutoff and type(opened) is bool,
                 'invalid actual SHSE calendar row', 'calendar-invalid')
        aliases = groups.setdefault(day, {})
        _require(alias not in aliases, 'duplicate SHSE calendar alias', 'calendar-duplicate-alias')
        aliases[alias] = opened
    visited = []
    day = cutoff
    while True:
        aliases = groups.get(day)
        _require(bool(aliases), 'missing cutoff or intervening SHSE calendar day', 'calendar-gap')
        _require(len(set(aliases.values())) == 1, 'SSE/SHSE calendar conflict', 'calendar-alias-conflict')
        opened = next(iter(aliases.values()))
        visited.append({'trade_date': day.isoformat(), 'is_open': opened, 'aliases': sorted(aliases)})
        if opened:
            break
        day -= timedelta(days=1)
    basis = {'format_version': 'markethub-shse-calendar-basis-v1', 'policy_version': CALENDAR_POLICY_VERSION,
             'relation': 'ref.trade_calendar', 'logical_exchange': 'SHSE', 'accepted_exchange_aliases': ['SSE', 'SHSE'],
             'timezone': 'Asia/Shanghai', 'cutoff_local': '15:30:00',
             'cutoff_rule': 'before_cutoff_excludes_local_date', 'cutoff_date': cutoff.isoformat(),
             'required_membership_fresh_through': day.isoformat(), 'rows': list(reversed(visited))}
    return {'evaluated_at_utc': evaluated_utc, 'basis': basis, 'basis_sha256': _hash(basis),
            'required_membership_fresh_through': day.isoformat()}


def _authenticated_parent(cursor: Any, descriptor: Mapping[str, object]) -> Any:
    from quotemux_packages.derived_stock_reference import HistoricalParentSnapshot
    from quotemux_packages.derived_stock_reference.contracts import FIELDS, PARENT_INPUT_ID, PARENT_CONTENT_SHA256
    _require(descriptor.get('input_id') == PARENT_INPUT_ID and descriptor.get('content_sha256') == PARENT_CONTENT_SHA256,
             'historical parent descriptor substitution', 'parent-identity-mismatch')
    cursor.execute('''select input_id,provider,content_sha256,request_status,source_refreshed_at,
        fresh_through,candidate_count,format_version,scope,contract_version,details
        from audit.stock_authority_input where input_id=%s''', (PARENT_INPUT_ID,))
    row = cursor.fetchone()
    _require(row is not None, 'actual immutable historical parent is missing', 'parent-missing')
    _require(row['input_id'] == PARENT_INPUT_ID and row['provider'] == 'tushare'
             and row['request_status'] == 'accepted' and row['content_sha256'] == PARENT_CONTENT_SHA256
             and type(row['candidate_count']) is int and row['candidate_count'] == 5922
             and all(row[key] is None for key in ('format_version', 'scope', 'contract_version', 'details'))
             and _utc(row['source_refreshed_at']) == _utc(descriptor['source_refreshed_at_utc'])
             and _day(row['fresh_through']).isoformat() == descriptor['fresh_through'],
             'actual historical metadata does not match accepted legacy parent', 'parent-metadata-mismatch')
    cursor.execute('select ' + ','.join(FIELDS) + ',owned_fields,details from audit.stock_authority_input_item where input_id=%s order by code', (PARENT_INPUT_ID,))
    records = cursor.fetchall()
    _require(len(records) == 5922 and all(record['owned_fields'] is None and record['details'] is None for record in records),
             'complete legacy historical item set required', 'parent-items-mismatch')
    items = []
    for record in records:
        normalized = {}
        for field in FIELDS:
            value = record[field]
            value = value.isoformat() if type(value) is date else value
            value = '' if value is None and field in ('listed_date', 'delisted_date') else value
            _require(type(value) is str, 'legacy normalized field type changed', 'parent-items-mismatch')
            normalized[field] = value
        items.append(normalized)
    _require(len({item['code'] for item in items}) == 5922 and [item['code'] for item in items] == sorted(item['code'] for item in items)
             and _hash(items) == PARENT_CONTENT_SHA256, 'legacy nine-field content authentication failed', 'parent-items-mismatch')
    source_time = _utc(row['source_refreshed_at'])
    _require(_hash({'provider': 'tushare', 'content_sha256': PARENT_CONTENT_SHA256,
                    'fresh_through': descriptor['fresh_through'], 'source_refreshed_at_utc': source_time}) == PARENT_INPUT_ID,
             'legacy input identity authentication failed', 'parent-identity-mismatch')
    return HistoricalParentSnapshot(input_id=PARENT_INPUT_ID, provider='tushare', format_version=None, contract_version=None,
                                   content_sha256=PARENT_CONTENT_SHA256, candidate_count=5922, source_refreshed_at_utc=source_time,
                                   fresh_through=descriptor['fresh_through'], items=tuple(items))


def dry_run_authority_bundle(payload: object, *, connection_factory: Callable[[], Any],
                             operator: ControlledOperatorInputs, run_key: str = '') -> dict[str, object]:
    """Authenticate real installed evidence in one read-only transaction."""
    if type(operator) is not ControlledOperatorInputs:
        raise NoGo('trusted operator configuration is required; source flags grant no authority')
    _require(callable(connection_factory), 'explicit connection factory required', 'database-unbound')
    validate_authority_bundle(payload)
    release = verify_installed_release(operator)
    supplied = _verified_bytes(operator)
    from psycopg.rows import dict_row
    from psycopg.pq import TransactionStatus
    from psycopg import Error as DatabaseError
    from quotemux.stock_reference_authority import StockAuthorityInputError, StockReferenceMigrationError
    from quotemux.stock_reference_authority_derived_shse import load_derived_shse_stock_authority_input, reconcile_derived_shse_stock_authority_input
    from quotemux.stock_reference_authority_derived_shse_schema import assert_derived_shse_stock_reference_authority_schema
    from quotemux_packages.derived_stock_reference import replay_stock_authority
    connection = connection_factory()
    try:
        _require(connection.autocommit is False and connection.info.transaction_status == TransactionStatus.IDLE,
                 'dry-run requires one fresh host-owned connection', 'database-transaction-invalid')
        with connection.transaction():
            with connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute('set transaction isolation level repeatable read read only')
                cursor.execute('select clock_timestamp() as evaluated_at_utc')
                calendar = _calendar(cursor, cursor.fetchone()['evaluated_at_utc'])
                assert_derived_shse_stock_reference_authority_schema(cursor)
                parent = _authenticated_parent(cursor, payload['children']['accepted_parent'])
                verified = replay_stock_authority(payload, supplied_bytes=supplied, parent_snapshot=parent)
                required = calendar['required_membership_fresh_through']
                _require(_day(verified['membership_fresh_through']) >= _day(required),
                         'source membership does not cover the actual completed SHSE day', 'membership-stale')
                authority = load_derived_shse_stock_authority_input(verified, required_membership_fresh_through=required)
                result = reconcile_derived_shse_stock_authority_input(cursor, authority,
                    required_membership_fresh_through=required, run_key=run_key, apply=False)
                calendar['source_membership_fresh_through'] = verified['membership_fresh_through']
                return {'decision': 'authenticated-scoped-dry-run', 'mode': 'dry-run', 'qualified': False,
                        'scope': dict(SCOPE), 'parent_authenticated': True, 'installed_release_verified': True,
                        'installed_release': release, 'installed_contract': {'derived_schema_version': DERIVED_SCHEMA_VERSION,
                            'calendar_policy_version': CALENDAR_POLICY_VERSION}, 'calendar': calendar,
                        'source_identity': _source_identity(verified), 'reconciliation': result.to_payload(),
                        'global_catalog_authorized': False, 'mutation_performed': False,
                        'write_orchestration_bound': False}
    except NoGo:
        raise
    except (ValueError, StockAuthorityInputError, StockReferenceMigrationError, DatabaseError) as exc:
        raise NoGo(str(exc), code='authenticated-revalidation-failed') from exc
    finally:
        connection.close()


def apply_authority_bundle(*args: object, **kwargs: object) -> dict[str, object]:
    """No source, DSN, flag or prior receipt can supply the missing real gate."""
    raise NoGo('trusted continuous dual-lease maintenance and actual #41 release gate are unbound; write admission unavailable',
               code='maintenance-orchestration-unbound')


def _source_identity(value: Mapping[str, object]) -> dict[str, object]:
    return {key: value[key] for key in ('content_sha256', 'input_id', 'bundle_sha256', 'fresh_through', 'membership_fresh_through')} | {
        'item_set_sha256': _hash([{'market': item['market'], 'code': item['code'], 'item_sha256': item['item_sha256']} for item in value['items']]),
        'source_refreshed_at_as_recorded': value['source_refreshed_at'], 'source_refreshed_at_utc': _utc(value['source_refreshed_at'])}


def _without_locators(value: object) -> object:
    if type(value) is dict:
        return {key: _without_locators(child) for key, child in value.items() if key not in ('source_file', 'path')}
    if type(value) is list:
        return [_without_locators(child) for child in value]
    return value


def _lineage(value: Mapping[str, object], supplied: Mapping[str, bytes]) -> dict[str, object]:
    children = value['children']
    historical = _without_locators(children['accepted_parent'])
    historical['source_refreshed_at_as_recorded'] = historical['source_refreshed_at_utc']
    historical['source_refreshed_at_utc'] = _utc(historical['source_refreshed_at_utc'])
    official = _without_locators(children['official_membership'])
    official['source_started_at_as_recorded'] = official['source_started_at_utc']
    official['source_refreshed_at_as_recorded'] = official['source_refreshed_at_utc']
    official['source_started_at_utc'] = _utc(official['source_started_at_utc'])
    official['source_refreshed_at_utc'] = _utc(official['source_refreshed_at_utc'])
    return {'historical_parent': historical, 'official_membership_child': official,
            'issuer_event_bridge_child': _without_locators(children['issuer_event_bridge']),
            'controlled_artifact_set_sha256': _hash([{'sha256': digest, 'bytes': len(raw)} for digest, raw in sorted(supplied.items())]),
            'bounded_external_review_pin': {'sha256': '61d11bdd782f281e7ad3653fb0b97dc354e4e7a7979a854d2d75dc89a7f273cb',
                'scope': 'offline_bounded_relation_review_not_admission_authority'}}


def _active_cursor(cursor: Any, *, publication_lock: bool = False) -> None:
    from psycopg.pq import TransactionStatus
    connection = getattr(cursor, 'connection', None)
    _require(connection is not None and connection.autocommit is False and connection.info.transaction_status == TransactionStatus.INTRANS,
             'one active host-owned transaction required', 'database-transaction-invalid')
    if publication_lock:
        cursor.execute("""select exists (select 1 from pg_locks where locktype='advisory'
            and pid=pg_backend_pid() and mode='ExclusiveLock' and granted and objsubid=1
            and classid=((hashtext('markethub:stock-fact-publication')::bigint >> 32) & 4294967295)::oid
            and objid=(hashtext('markethub:stock-fact-publication')::bigint & 4294967295)::oid) as held""")
        _require(cursor.fetchone()['held'] is True, 'actual stock-fact publication lock required', 'publication-lock-missing')


def _authenticated_current(cursor: Any, payload: object, operator: ControlledOperatorInputs) -> tuple[Any, dict, dict, dict]:
    """SELECT-only current evidence; no stored/serialized acceptance context."""
    _active_cursor(cursor)
    cursor.execute('select clock_timestamp() as evaluated_at_utc')
    calendar = _calendar(cursor, cursor.fetchone()['evaluated_at_utc'])
    release = verify_installed_release(operator)
    supplied = _verified_bytes(operator)
    from quotemux.stock_reference_authority_derived_shse_schema import assert_derived_shse_stock_reference_authority_schema
    from quotemux.stock_reference_authority_derived_shse import load_derived_shse_stock_authority_input
    from quotemux_packages.derived_stock_reference import replay_stock_authority
    assert_derived_shse_stock_reference_authority_schema(cursor)
    validate_authority_bundle(payload)
    parent = _authenticated_parent(cursor, payload['children']['accepted_parent'])
    verified = replay_stock_authority(payload, supplied_bytes=supplied, parent_snapshot=parent)
    _require(_day(verified['membership_fresh_through']) >= _day(calendar['required_membership_fresh_through']),
             'source membership does not cover the actual completed SHSE day', 'membership-stale')
    value = load_derived_shse_stock_authority_input(verified, required_membership_fresh_through=calendar['required_membership_fresh_through'])
    calendar['source_membership_fresh_through'] = verified['membership_fresh_through']
    return value, calendar, release, supplied


def authenticate_derived_shse_authority(cursor: Any, payload: object, *,
                                      operator: ControlledOperatorInputs) -> tuple[Any, dict, dict, dict[str, bytes]]:
    """Read/replay current authority before writes using the caller's cursor.

    Requires the actual active transaction and stock-fact publication lock.
    Returns the typed core input plus current calendar, verified release and
    supplied bytes. It creates no connection, transaction or maintenance
    authority; serialized acceptance contexts are not an input.
    """
    from psycopg import Error as DatabaseError
    from quotemux.stock_reference_authority import StockAuthorityInputError, StockReferenceMigrationError
    _require(type(operator) is ControlledOperatorInputs,
             'trusted operator configuration required', 'installed-release-unbound')
    try:
        _active_cursor(cursor, publication_lock=True)
        return _authenticated_current(cursor, payload, operator)
    except NoGo:
        raise
    except OSError as exc:
        raise NoGo(str(exc), code='artifact-evidence-unavailable') from exc
    except DatabaseError as exc:
        raise NoGo(str(exc), code='database-evidence-unavailable') from exc
    except (ValueError, StockAuthorityInputError, StockReferenceMigrationError) as exc:
        raise NoGo(str(exc), code='current-revalidation-failed') from exc


def make_host_receipt_factory(payload: object, *, operator: ControlledOperatorInputs) -> Callable[[Any, Any, str], Mapping[str, object]]:
    """Construct the exact receipt only after core's complete state readback.

    This SELECT-only callback grants no maintenance authority and performs no
    commit. The separately installed maintenance driver must authenticate every
    input before first write and hold its real continuous dual lease / #41 gate.
    It must pass this callback to core within the same applying transaction.
    """
    _require(type(operator) is ControlledOperatorInputs, 'trusted operator configuration required', 'installed-release-unbound')
    frozen_payload = json.loads(_canonical(payload))

    def receipt_factory(cursor: Any, plan: Any, run_key: str) -> Mapping[str, object]:
        authority, calendar, release, supplied = authenticate_derived_shse_authority(cursor, frozen_payload, operator=operator)
        _require(plan.to_payload()['proposed_input_id'] == authority.input_id,
                 'receipt plan/source identity conflict', 'output-identity-mismatch')
        cursor.execute('select txid_current()::text as transaction_id, transaction_timestamp() as transaction_started_at_utc, clock_timestamp() as validated_at_utc')
        transaction = cursor.fetchone()
        value = authority.to_payload()
        receipt = {'format_version': 'markethub-derived-shse-host-receipt-v1', 'run_key': run_key,
            'transaction_result': 'committed', 'tuple': {'format_version': FORMAT_VERSION, 'provider': PROVIDER, 'contract_version': CONTRACT_VERSION},
            'scope': dict(SCOPE), 'installed_release': release,
            'installed_contract': {'derived_schema_version': DERIVED_SCHEMA_VERSION, 'calendar_policy_version': CALENDAR_POLICY_VERSION},
            'calendar': calendar, 'source_identity': _source_identity(value), 'lineage': _lineage(value, supplied),
            'output': {'effective_rows_sha256': _hash(list(plan.rows)), 'field_actions_sha256': _hash(list(plan.field_actions)),
                'normalized_output_sha256': plan.normalized_output_sha256, 'candidate_count': len(authority.items),
                'effective_row_count': len(plan.rows), 'field_action_count': len(plan.field_actions)},
            'transaction': {'transaction_id': transaction['transaction_id'],
                'transaction_started_at_utc': _utc(transaction['transaction_started_at_utc']), 'validated_at_utc': _utc(transaction['validated_at_utc'])}}
        receipt['transaction']['transaction_sha256'] = _hash(receipt)
        from quotemux.stock_reference_authority_derived_shse import validate_derived_shse_host_receipt
        return validate_derived_shse_host_receipt(receipt, authority_input=authority, plan=plan, run_key=run_key,
            required_membership_fresh_through=calendar['required_membership_fresh_through'])
    return receipt_factory


def revalidate_host_replay(cursor: Any, payload: object, *, operator: ControlledOperatorInputs, run_key: str) -> dict[str, object]:
    """Return current revalidation separately; never mutate the original receipt.

    A real maintenance driver owns the current lock and transaction. This utility
    is intentionally unreachable from write CLI admission in this release slice.
    """
    from psycopg import Error as DatabaseError
    from psycopg.pq import TransactionStatus
    from quotemux.stock_reference_authority import StockAuthorityInputError, StockReferenceMigrationError
    _active_cursor(cursor, publication_lock=True)
    _require(type(run_key) is str and bool(run_key.strip()), 'explicit replay run key required', 'run-key-invalid')
    cursor.execute('select txid_current()::text as transaction_id, transaction_timestamp() as transaction_started_at_utc, clock_timestamp() as validated_at_utc')
    transaction = cursor.fetchone()
    cursor.execute('select input_id,input_sha256,provider,format_version,scope,contract_version,details,audit_content_sha256,normalized_output_sha256 from audit.stock_reference_reconciliation where run_key=%s', (run_key,))
    stored = cursor.fetchone()
    _require(stored is not None and type(stored['details']) is dict and type(stored['details'].get('receipt')) is dict,
             'historical original receipt is unavailable', 'receipt-missing')
    details = stored['details']
    original = json.loads(_canonical(details['receipt']))
    original_hash = details.get('receipt_sha256')
    failures = []
    release = calendar = source = lineage_hash = current_rows_hash = None
    expected_rows_hash = original.get('output', {}).get('effective_rows_sha256')
    try:
        _require(_hash(details) == stored['audit_content_sha256'] and _hash(original) == original_hash,
                 'original immutable receipt integrity failure', 'receipt-integrity-failed')
        authority, calendar, release, supplied = authenticate_derived_shse_authority(cursor, payload, operator=operator)
        value = authority.to_payload()
        source = {key: _source_identity(value)[key] for key in ('content_sha256', 'input_id', 'bundle_sha256', 'item_set_sha256')}
        lineage_hash = _hash(_lineage(value, supplied))
        _require(stored['input_id'] == authority.input_id and stored['input_sha256'] == authority.content_sha256
                 and stored['provider'] == PROVIDER and stored['format_version'] == FORMAT_VERSION
                 and stored['contract_version'] == CONTRACT_VERSION and stored['scope'] == SCOPE
                 and original['run_key'] == run_key, 'run-key tuple/input/scope conflict', 'run-key-conflict')
        _require(all(original['source_identity'][key] == source[key] for key in source),
                 'replay source identity changed', 'source-identity-drift')
        _require(original['installed_release'] == release, 'installed release changed since original receipt', 'installed-release-drift')
        from quotemux.stock_reference_authority_derived_shse import reconcile_derived_shse_stock_authority_input
        result = reconcile_derived_shse_stock_authority_input(cursor, authority,
            required_membership_fresh_through=calendar['required_membership_fresh_through'], run_key=run_key, apply=False).to_payload()
        current_rows_hash = result['current_revalidation_context']['current_effective_rows_sha256']
        _require(current_rows_hash == expected_rows_hash, 'current complete effective rows drifted', 'current-row-binding-drift')
    except NoGo as exc:
        failures.append(exc.code)
    except (ValueError, StockAuthorityInputError, StockReferenceMigrationError):
        failures.append('current-revalidation-failed')
    except DatabaseError:
        failures.append('database-evidence-unavailable')
    if cursor.connection.info.transaction_status == TransactionStatus.INTRANS:
        cursor.execute('select clock_timestamp() as validated_at_utc')
        validated_at = cursor.fetchone()['validated_at_utc']
    else:
        # An aborted PostgreSQL transaction permits no follow-up query. The
        # failed evidence uses its last actual DB clock and cannot pass.
        failures.append('database-transaction-aborted')
        validated_at = transaction['validated_at_utc']
    revalidation = {'format_version': 'markethub-derived-shse-host-revalidation-v1', 'run_key': run_key,
        'original_receipt_sha256': original_hash, 'installed_release': release,
        'installed_contract': {'derived_schema_version': DERIVED_SCHEMA_VERSION, 'calendar_policy_version': CALENDAR_POLICY_VERSION},
        'calendar': calendar, 'source_identity': source, 'lineage_summary_sha256': lineage_hash,
        'current_effective_rows_sha256': current_rows_hash, 'expected_effective_rows_sha256': expected_rows_hash,
        'original_normalized_output_sha256': original.get('output', {}).get('normalized_output_sha256'),
        'validation_transaction_id': transaction['transaction_id'], 'transaction_started_at_utc': _utc(transaction['transaction_started_at_utc']),
        'validated_at_utc': _utc(validated_at), 'result': 'failed' if failures else 'passed', 'failure_codes': sorted(set(failures))}
    revalidation['revalidation_sha256'] = _hash(revalidation)
    return {'format_version': 'markethub-derived-shse-host-replay-v1', 'original_receipt': original,
            'original_receipt_sha256': original_hash, 'revalidation': revalidation}
