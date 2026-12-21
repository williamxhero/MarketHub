from __future__ import annotations

import base64
import binascii
from datetime import datetime
from functools import partial
from io import BytesIO
import json
import os
import shutil
import threading
import uuid
import zipfile
from dataclasses import replace
from pathlib import Path
from pathlib import PurePosixPath
from urllib.parse import quote

import pandas as pd
from psycopg.types.json import Jsonb
from quotemux.capabilities import get_capability_config_root, get_capability_definition, list_public_api_bindings, normalize_capability_id
from quotemux.config_runtime import ContractPolicyOverride, SourceInstanceConfig, get_config_runtime
from quotemux.contracts.policies import get_contract_policy, list_contract_policies
from quotemux.contracts.registry import get_contract_allowed_merge_strategies, get_contract_result_shape, list_contract_names
from quotemux.contracts.strategies import list_merge_strategies
from quotemux.futures import resume_future_1m_coverage_backfill as _resume_future_1m_coverage_backfill
from quotemux.infra.db.availability import get_fact_ref_availability
from quotemux.provider_timeout.policy import default_capability_timeout_policy, default_provider_timeout_policy
from quotemux.store.cache_db import execute_many, execute_sql, query_dataframe
from quotemux.runtime_core.audit import read_fallback_summary, record_provider_event
from quotemux.runtime_core.health import get_provider_metrics
from quotemux.source_packages.registry import clear_loaded_source_package_modules, refresh_default_source_package_registry
from quotemux.store.admin import CachePolicyUpdate, CapturePolicyPayload, QuoteMuxCacheAdmin, QuoteMuxCaptureAdmin
from quotemux.store.capture import QuoteMuxCaptureJob
from quotemux.store.default_update_policy import cache_enabled_from_ttl_days as default_cache_enabled_from_ttl_days, get_capability_update_policy_default, ttl_seconds_from_days as default_ttl_seconds_from_days
from quotemux.store.postgres import CACHE_NEVER_EXPIRE_TTL_SECONDS, _coverage_mode_for_capability, _key_fields_for_capability, _request_scope_fields_for_capability, _time_field_for_capability
from quotemux.store.timeout_admin import QuoteMuxTimeoutAdmin
from services.minute_coverage_read_model import finalize_stock_1m_daily_coverage_state
from services.daily_coverage_read_model import ensure_current_stock_daily_coverage
from services.dataset_versions import require_current
from services.futures_repair_evidence import ManagedBackAdjustedRepairEvidenceRegistry
from services.futures_1m_completeness import (
    carry_forward_current_back_adjusted_completeness,
    get_futures_1m_completeness_rebuild_health as _get_futures_1m_completeness_rebuild_health,
    list_futures_1m_completeness_rebuilds as _list_futures_1m_completeness_rebuilds,
    process_next_futures_1m_completeness_rebuild,
    retry_futures_1m_completeness_rebuild as _retry_futures_1m_completeness_rebuild,
)
from services.future_contract_reference_read_model import (
    finalize_future_contract_reference_state,
)
from services.dataset_versions import require_dataset_version
from services.runtime_memory import run_with_memory_log


MANIFEST_FILE_NAME = "quotemux_package.json"
SECONDS_PER_DAY = 86400
DEFAULT_TTL_DAYS = 365


def list_futures_1m_completeness_rebuilds(limit: int = 50) -> list[dict[str, object]]:
    return _list_futures_1m_completeness_rebuilds(limit)


def retry_futures_1m_completeness_rebuild(rebuild_id: int) -> dict[str, object]:
    return _retry_futures_1m_completeness_rebuild(rebuild_id)


def get_futures_1m_completeness_rebuild_health() -> dict[str, object]:
    return _get_futures_1m_completeness_rebuild_health()
DEFAULT_TTL_SECONDS = DEFAULT_TTL_DAYS * SECONDS_PER_DAY
_CACHE_ADMIN = QuoteMuxCacheAdmin()
_TIMEOUT_ADMIN = QuoteMuxTimeoutAdmin()
_CAPTURE_ADMIN: QuoteMuxCaptureAdmin | None = None
_WARMUP_RUNNER_LOCK = threading.Lock()

WARMUP_TASK_STATUS_QUEUED = 'queued'
WARMUP_TASK_STATUS_RUNNING = 'running'
WARMUP_TASK_STATUS_SUCCESS = 'success'
WARMUP_TASK_STATUS_FAILED = 'failed'
WARMUP_ACTIVE_TASK_STATUSES = (WARMUP_TASK_STATUS_QUEUED, WARMUP_TASK_STATUS_RUNNING)

WARMUP_ITEM_STATUS_QUEUED = 'queued'
WARMUP_ITEM_STATUS_RUNNING = 'running'
WARMUP_ITEM_STATUS_SUCCESS = 'success'
WARMUP_ITEM_STATUS_FAILED = 'failed'
WARMUP_ITEM_STATUS_SKIPPED = 'skipped'
WARMUP_FINISHED_ITEM_STATUSES = (WARMUP_ITEM_STATUS_SUCCESS, WARMUP_ITEM_STATUS_FAILED, WARMUP_ITEM_STATUS_SKIPPED)

WARMUP_SCHEMA_SQL = (
    "create table if not exists admin_warmup_tasks (task_id text primary key, status text not null, created_at timestamp without time zone not null default now(), started_at timestamp without time zone, finished_at timestamp without time zone, error_message text not null default '')",
    "create table if not exists admin_warmup_items (task_id text not null references admin_warmup_tasks(task_id) on delete cascade, position integer not null, capability_id text not null, status text not null, capture_run_id bigint, started_at timestamp without time zone, finished_at timestamp without time zone, error_message text not null default '', detail_json jsonb not null default '{}'::jsonb, primary key (task_id, position))",
    "alter table if exists admin_warmup_tasks add column if not exists created_at timestamp without time zone not null default now(), add column if not exists started_at timestamp without time zone, add column if not exists finished_at timestamp without time zone, add column if not exists error_message text not null default ''",
    "alter table if exists admin_warmup_items add column if not exists capture_run_id bigint, add column if not exists started_at timestamp without time zone, add column if not exists finished_at timestamp without time zone, add column if not exists error_message text not null default '', add column if not exists detail_json jsonb not null default '{}'::jsonb",
    "create index if not exists idx_admin_warmup_tasks_created_at on admin_warmup_tasks (created_at desc)",
    "create index if not exists idx_admin_warmup_tasks_status on admin_warmup_tasks (status, created_at desc)",
    "create index if not exists idx_admin_warmup_items_task_position on admin_warmup_items (task_id, position asc)",
)

_WARMUP_SCHEMA_READY = False
_WARMUP_SCHEMA_FAILED = False
_WARMUP_SCHEMA_ERROR = ''
_WARMUP_SCHEMA_LOCK = threading.Lock()


def _swagger_operation_href(api_path: str, openapi_schema: dict[str, object] | None) -> str:
    if openapi_schema is None:
        return "/api/openapi"
    paths = openapi_schema.get("paths", {})
    if not isinstance(paths, dict):
        return "/api/openapi"
    path_item = paths.get(api_path, {})
    if not isinstance(path_item, dict):
        return "/api/openapi"
    for method in ("get", "post", "put", "delete", "patch"):
        operation = path_item.get(method, {})
        if not isinstance(operation, dict):
            continue
        operation_id = str(operation.get("operationId", ""))
        tags = operation.get("tags", [])
        tag = str(tags[0]) if isinstance(tags, list) and tags != [] else "default"
        if operation_id != "":
            return f"/api/openapi#/{quote(tag, safe='')}/{quote(operation_id, safe='')}"
    return "/api/openapi"


def _api_doc_payload_by_path(openapi_schema: dict[str, object] | None = None) -> dict[str, dict[str, str]]:
    payloads: dict[str, dict[str, str]] = {}
    for item in list_public_api_bindings():
        if item.api_path == "" or item.api_path == "/api/health":
            continue
        payloads[item.api_path] = {"path": item.api_path, "href": _swagger_operation_href(item.api_path, openapi_schema)}
    return payloads


def _api_doc_payloads(api_paths: tuple[str, ...], payloads_by_path: dict[str, dict[str, str]]) -> list[dict[str, str]]:
    return [payloads_by_path[api_path] for api_path in api_paths if api_path in payloads_by_path]


def _runtime():
    return get_config_runtime()


def _ensure_warmup_capture_storage(capability_id: str) -> str:
    """Initialize cache and capture policy rows before a warmup request runs."""
    root_capability_id = get_capability_config_root(capability_id)
    try:
        cache_policy = _CACHE_ADMIN.get_policy(root_capability_id)
    except Exception as exc:
        raise RuntimeError(f'预热缓存策略存储初始化失败: {root_capability_id}: {exc}') from exc
    if not isinstance(cache_policy, dict) or str(cache_policy.get('capability_id', '')) != root_capability_id:
        raise RuntimeError(f'预热缓存策略缺失: {root_capability_id}')
    try:
        capture_policy = _capture_admin().get_policy(root_capability_id)
    except Exception as exc:
        raise RuntimeError(f'预热采集策略存储初始化失败: {root_capability_id}: {exc}') from exc
    if not isinstance(capture_policy, dict) or str(capture_policy.get('capability_id', '')) != root_capability_id:
        raise RuntimeError(f'预热采集策略缺失: {root_capability_id}')
    return root_capability_id


def _capture_admin():
    global _CAPTURE_ADMIN
    if _CAPTURE_ADMIN is None:
        class _DatasetVersionGuard:
            @staticmethod
            def require_current(capability_id: str, expected_version: str) -> str:
                return require_current(capability_id, expected_version)

        _CAPTURE_ADMIN = QuoteMuxCaptureAdmin(job=QuoteMuxCaptureJob(
            back_adjusted_repair_evidence=ManagedBackAdjustedRepairEvidenceRegistry(),
            dataset_version_guard=_DatasetVersionGuard(),
        ))
    return _CAPTURE_ADMIN


def _project_root() -> Path:
    env_root = os.getenv("MARKETHUB_PROJECT_ROOT", "")
    if env_root != "":
        return Path(env_root)
    return Path(__file__).resolve().parents[4]


def _admin_state_path() -> Path:
    return _project_root() / "config_runtime" / "admin_state.json"


def _managed_source_packages_root() -> Path:
    return _project_root() / "source_packages"


def _managed_namespace_root() -> Path:
    return _managed_source_packages_root() / "quotemux_packages"


def _managed_archive_upload_root() -> Path:
    return _managed_source_packages_root() / "uploaded_archives"


def _read_admin_state() -> dict[str, object]:
    state_path = _admin_state_path()
    if not state_path.is_file():
        return {"unregistered_package_ids": []}
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        return {"unregistered_package_ids": []}
    return payload


def _write_admin_state(payload: dict[str, object]) -> None:
    state_path = _admin_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _unregistered_package_ids() -> tuple[str, ...]:
    payload = _read_admin_state()
    package_ids = payload.get("unregistered_package_ids", [])
    if not isinstance(package_ids, list):
        return ()
    return tuple(str(item) for item in package_ids)


def _save_unregistered_package_ids(package_ids: tuple[str, ...]) -> None:
    _write_admin_state({"unregistered_package_ids": list(dict.fromkeys(sorted(package_ids)))})


def _visible_manifests():
    unregistered = set(_unregistered_package_ids())
    return tuple(item for item in _runtime().list_source_packages() if item.package_id not in unregistered)


def _sort_manifests_by_priority(manifests) -> tuple[object, ...]:
    package_priority = {item.package_id: item.priority for item in _runtime().list_source_instances()}
    return tuple(sorted(manifests, key=lambda item: (package_priority.get(item.package_id, 100), item.package_id)))


def _ensure_managed_import_root() -> tuple[str, ...]:
    managed_root = _managed_source_packages_root()
    managed_root.mkdir(parents=True, exist_ok=True)
    return _register_managed_import_root(managed_root, ())


def _read_manifest_package_id(package_root: Path) -> str:
    manifest_path = package_root / MANIFEST_FILE_NAME
    if not manifest_path.is_file():
        return ""
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("package_id", ""))


def _read_manifest_handler_targets(package_root: Path) -> tuple[str, ...]:
    manifest_path = package_root / MANIFEST_FILE_NAME
    if not manifest_path.is_file():
        return ()
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        return ()
    handler_targets = payload.get("handler_targets", {})
    if not isinstance(handler_targets, dict):
        return ()
    return tuple(str(item) for item in handler_targets.values())


def _uses_quotemux_namespace(package_root: Path) -> bool:
    return any(target.startswith("quotemux_packages.") for target in _read_manifest_handler_targets(package_root))


def _copy_ignore_patterns(_: str, names: list[str]) -> set[str]:
    ignored = {"__pycache__", ".git", ".venv", "venv", "build", "dist"}
    return {name for name in names if name in ignored or name.endswith(".pyc") or name.endswith(".egg-info")}


def _package_directory_name(package_root: Path) -> str:
    package_id = _read_manifest_package_id(package_root)
    if package_id != "":
        return package_id
    return package_root.name


def _safe_upload_parts(path_text: str) -> tuple[str, ...]:
    clean_path = path_text.replace("\\", "/")
    pure_path = PurePosixPath(clean_path)
    if pure_path.is_absolute():
        raise ValueError(f"闈炴硶鏂囦欢璺緞: {path_text}")
    parts = tuple(part for part in pure_path.parts if part not in {"", "."})
    if parts == () or ".." in parts:
        raise ValueError(f"闈炴硶鏂囦欢璺緞: {path_text}")
    return parts


def _copy_package_to_managed_root(source_root: Path) -> tuple[Path, Path]:
    if _uses_quotemux_namespace(source_root):
        import_root = _managed_namespace_root()
        target_root = import_root / source_root.name
    else:
        import_root = _managed_source_packages_root()
        target_root = import_root / source_root.name
    import_root.mkdir(parents=True, exist_ok=True)
    if target_root == source_root:
        return import_root, target_root
    shutil.copytree(source_root, target_root, dirs_exist_ok=True, ignore=_copy_ignore_patterns)
    return import_root, target_root


def _path_is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _iter_import_root_manifest_paths(import_root: Path) -> tuple[Path, ...]:
    if not import_root.exists():
        return ()
    candidates = [import_root / MANIFEST_FILE_NAME]
    candidates.extend(import_root.glob(f"*/{MANIFEST_FILE_NAME}"))
    candidates.extend(import_root.glob(f"*/*/{MANIFEST_FILE_NAME}"))
    return tuple(path for path in sorted(set(candidates)) if path.is_file())


def _read_import_root_package_ids(import_root: Path) -> tuple[str, ...]:
    package_ids: list[str] = []
    for manifest_path in _iter_import_root_manifest_paths(import_root):
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            package_id = str(payload.get("package_id", ""))
            if package_id != "":
                package_ids.append(package_id)
    return tuple(package_ids)


def _keep_import_root(root_text: str, import_root: Path, package_ids: tuple[str, ...]) -> bool:
    root_path = Path(root_text)
    if _path_is_relative_to(root_path, import_root) or _path_is_relative_to(import_root, root_path):
        return False
    if package_ids == ():
        return True
    root_package_ids = set(_read_import_root_package_ids(root_path))
    return root_package_ids.isdisjoint(package_ids)


def _register_managed_import_root(import_root: Path, package_ids: tuple[str, ...]) -> tuple[str, ...]:
    store = _runtime()._store
    root_text = str(import_root)
    original_roots = store.read_import_roots()
    current_roots = tuple(root for root in original_roots if _keep_import_root(root, import_root, package_ids))
    next_roots = tuple(dict.fromkeys((root_text, *current_roots)))
    store.write_import_roots(next_roots)
    try:
        clear_loaded_source_package_modules()
        refresh_default_source_package_registry()
        _runtime().ensure_initialized()
    except Exception:
        store.write_import_roots(original_roots)
        clear_loaded_source_package_modules()
        refresh_default_source_package_registry()
        raise
    return store.read_import_roots()


def _is_uploaded_package_file(parts: tuple[str, ...]) -> bool:
    return not any(part == "__pycache__" or part.endswith(".pyc") for part in parts)


def _write_uploaded_file(managed_root: Path, parts: tuple[str, ...], content: bytes) -> Path:
    if len(parts) == 1:
        target_parts = ("uploaded_source_package", parts[0])
    else:
        target_parts = parts
    target_path = managed_root.joinpath(*target_parts)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(content)
    return managed_root / target_parts[0]


def _finish_imported_target_roots(target_roots: tuple[Path, ...]) -> dict[str, object]:
    if target_roots == ():
        raise KeyError("上传目录为空")
    namespace_roots = tuple(target_root for target_root in target_roots if _uses_quotemux_namespace(target_root))
    import_root = _managed_source_packages_root()
    if namespace_roots != ():
        import_root = _managed_namespace_root()
        import_root.mkdir(parents=True, exist_ok=True)
        for target_root in namespace_roots:
            shutil.copytree(target_root, import_root / _package_directory_name(target_root), dirs_exist_ok=True, ignore=_copy_ignore_patterns)
    imported_package_ids: list[str] = []
    imported_roots = namespace_roots if namespace_roots != () else target_roots
    for target_root in imported_roots:
        package_id = _read_manifest_package_id(target_root)
        imported_package_ids.extend(_candidate_package_ids(package_id, target_root.name))
    _register_managed_import_root(import_root, tuple(imported_package_ids))
    restored_package_ids = _restore_package_registration(tuple(imported_package_ids))
    if restored_package_ids == ():
        _remove_unregistered_ids(tuple(imported_package_ids))
    packages = refresh_source_packages()
    _record_admin_change("import_uploaded_source_package", "source_packages", {"package_ids": imported_package_ids, "restored_package_ids": list(restored_package_ids)})
    return {
        "import_roots": list(_runtime().list_import_roots()),
        "packages": packages,
    }


def _remove_unregistered_ids(package_ids: tuple[str, ...]) -> None:
    if package_ids == ():
        return
    unregistered = tuple(item for item in _unregistered_package_ids() if item not in package_ids)
    _save_unregistered_package_ids(unregistered)


def _known_package_ids() -> set[str]:
    return {manifest.package_id for manifest in _runtime().list_source_packages()}


def _candidate_package_ids(*values: str) -> tuple[str, ...]:
    package_ids: list[str] = []
    for value in values:
        if value == "":
            continue
        for candidate in (value, value.lower()):
            if candidate not in package_ids:
                package_ids.append(candidate)
    return tuple(package_ids)


def _restore_package_registration(package_ids: tuple[str, ...]) -> tuple[str, ...]:
    known_package_ids = _known_package_ids()
    hidden_package_ids = set(_unregistered_package_ids())
    restored_package_ids = tuple(package_id for package_id in package_ids if package_id in known_package_ids and package_id in hidden_package_ids)
    if restored_package_ids == ():
        return ()
    _remove_unregistered_ids(restored_package_ids)
    for instance in _runtime().list_source_instances():
        if instance.package_id in restored_package_ids:
            _runtime().update_source_instance_enabled(instance.instance_id, True)
    _restore_default_policy_sources(restored_package_ids)
    publish_runtime_profile("Console Package Import", f"鎭㈠娉ㄥ唽 {', '.join(restored_package_ids)}")
    return restored_package_ids


def _restore_default_policy_sources(package_ids: tuple[str, ...]) -> None:
    package_to_instance = _instance_package_index()
    instance_package_ids = {item.instance_id: item.package_id for item in _runtime().list_source_instances()}
    current_policies = _all_policies_by_contract()
    for default_policy in list_contract_policies():
        if not any(package_id in default_policy.source_order for package_id in package_ids):
            continue
        current_policy = current_policies[default_policy.name]
        current_packages = tuple(_package_id_for_source_id(source_id, instance_package_ids) for source_id in current_policy.source_order)
        ordered_packages: list[str] = []
        for default_package_id in default_policy.source_order:
            if default_package_id in current_packages or default_package_id in package_ids:
                ordered_packages.append(default_package_id)
        for current_package_id in current_packages:
            if current_package_id not in ordered_packages:
                ordered_packages.append(current_package_id)
        source_order = tuple(package_to_instance[package_id] for package_id in ordered_packages if package_id in package_to_instance)
        save_contract_policy_override(default_policy.name, current_policy.mode, source_order, current_policy.merge_strategy)


def _manifest_contract_matches(contract_name: str, manifest_contract_name: str) -> bool:
    if contract_name == manifest_contract_name:
        return True
    if contract_name.startswith(f"{manifest_contract_name}."):
        return True
    if contract_name == "reference.stock_basic" and manifest_contract_name in {"reference", "stocks.profile"}:
        return True
    return False


def _package_supports_contract(manifest, contract_name: str) -> bool:
    normalized = normalize_capability_id(contract_name)
    for manifest_contract_name in manifest.contract_names:
        if _manifest_contract_matches(normalized, manifest_contract_name):
            return True
    return False


def _instance_package_index() -> dict[str, str]:
    instances = sorted(_runtime().list_source_instances(), key=lambda item: (item.priority, item.instance_id))
    package_to_instance: dict[str, str] = {}
    for instance in instances:
        if instance.package_id not in package_to_instance:
            package_to_instance[instance.package_id] = instance.instance_id
    return package_to_instance


def _package_id_for_source_id(source_id: str, instance_package_ids: dict[str, str]) -> str:
    package_id = instance_package_ids.get(source_id, "")
    if package_id != "":
        return package_id
    return source_id


def _resolve_package_order_to_instances(package_ids: tuple[str, ...]) -> tuple[str, ...]:
    package_to_instance = _instance_package_index()
    source_order: list[str] = []
    for package_id in package_ids:
        instance_id = package_to_instance.get(package_id, "")
        if instance_id == "":
            continue
        source_order.append(instance_id)
        try:
            _runtime().update_source_instance_enabled(instance_id, True)
        except KeyError:
            continue
    return tuple(source_order)


def _visible_package_ids() -> tuple[str, ...]:
    return tuple(item.package_id for item in _visible_manifests())


def _validate_source_package_order(package_ids: tuple[str, ...]) -> tuple[str, ...]:
    visible_package_ids = _visible_package_ids()
    visible_set = set(visible_package_ids)
    package_set = set(package_ids)
    if len(package_ids) != len(package_set):
        raise ValueError("source package 排序包含重复 package")
    unknown_package_ids = tuple(package_id for package_id in package_ids if package_id not in visible_set)
    if unknown_package_ids != ():
        raise KeyError(f"未知 source package: {', '.join(unknown_package_ids)}")
    missing_package_ids = tuple(package_id for package_id in visible_package_ids if package_id not in package_set)
    if missing_package_ids != ():
        raise ValueError(f"source package 排序缺少 package: {', '.join(missing_package_ids)}")
    return package_ids


def _instances_by_package() -> dict[str, tuple[SourceInstanceConfig, ...]]:
    instances = sorted(_runtime().list_source_instances(), key=lambda item: (item.priority, item.instance_id))
    grouped: dict[str, list[SourceInstanceConfig]] = {}
    for instance in instances:
        if instance.package_id not in grouped:
            grouped[instance.package_id] = []
        grouped[instance.package_id].append(instance)
    return {package_id: tuple(items) for package_id, items in grouped.items()}


def _contract_enabled_package_ids(policy: ContractPolicyOverride) -> tuple[str, ...]:
    instance_package_ids = {item.instance_id: item.package_id for item in _runtime().list_source_instances()}
    package_ids: list[str] = []
    for source_id in policy.source_order:
        package_id = _package_id_for_source_id(source_id, instance_package_ids)
        if package_id not in package_ids:
            package_ids.append(package_id)
    return tuple(package_ids)


def _all_policies_by_contract() -> dict[str, ContractPolicyOverride]:
    current = {item.contract_name: item for item in _runtime().list_draft_policies()}
    policies: dict[str, ContractPolicyOverride] = {}
    for policy in list_contract_policies():
        override = current.get(policy.name)
        policies[policy.name] = ContractPolicyOverride(
            contract_name=policy.name,
            mode=policy.mode if override is None else override.mode,
            source_order=policy.source_order if override is None else override.source_order,
            merge_strategy=policy.merge_strategy if override is None or override.merge_strategy == "" else override.merge_strategy,
        )
    return policies


def _serialize_package(manifest) -> dict[str, object]:
    payload = manifest.to_dict()
    payload["health"] = _runtime().get_package_health(manifest.package_id).to_dict()
    payload["capability_ids"] = [item["capability_id"] for item in payload.get("capabilities", []) if isinstance(item, dict)]
    return payload


def _serialize_instance(instance: SourceInstanceConfig) -> dict[str, object]:
    payload = instance.to_dict()
    payload["secret_values"] = {field_name: "***" for field_name in instance.secret_values}
    return payload


def _serialize_profile(profile) -> dict[str, object]:
    payload = profile.to_dict()
    source_instances: list[dict[str, object]] = []
    for instance in profile.source_instances:
        source_instances.append(_serialize_instance(instance))
    payload["source_instances"] = source_instances
    return payload


def _serialize_policy(policy: ContractPolicyOverride) -> dict[str, object]:
    capability_id = get_capability_config_root(policy.contract_name)
    base_policy = get_contract_policy(capability_id)
    return {
        "capability_id": capability_id,
        "contract_name": policy.contract_name,
        "mode": policy.mode,
        "source_order": list(policy.source_order),
        "merge_strategy": policy.merge_strategy,
        "stage_namespace": list(base_policy.stage_namespace),
        "api_paths": list(get_capability_definition(capability_id).api_paths),
    }


def _default_cache_policy_payload(capability_id: str) -> dict[str, object]:
    root_capability_id = get_capability_config_root(capability_id)
    policy_default = get_capability_update_policy_default(root_capability_id)
    cache_enabled = default_cache_enabled_from_ttl_days(policy_default.cache_ttl_days)
    return {
        "capability_id": root_capability_id,
        "enabled": cache_enabled,
        "read_enabled": cache_enabled,
        "write_enabled": cache_enabled,
        "ttl_seconds": default_ttl_seconds_from_days(policy_default.cache_ttl_days),
        "time_field": _time_field_for_capability(root_capability_id),
        "key_fields": list(_key_fields_for_capability(root_capability_id)),
        "request_scope_fields": list(_request_scope_fields_for_capability(root_capability_id)),
        "coverage_mode": _coverage_mode_for_capability(root_capability_id),
    }


def _cache_policy_payload(capability_id: str) -> dict[str, object]:
    root_capability_id = get_capability_config_root(capability_id)
    try:
        return _CACHE_ADMIN.get_policy(root_capability_id)
    except Exception:
        return _default_cache_policy_payload(root_capability_id)


def _timeout_policy_payload(capability_id: str, available_package_ids: list[str]) -> dict[str, object]:
    root_capability_id = get_capability_config_root(capability_id)
    capability = _default_capability_timeout_payload(root_capability_id)
    try:
        capability_rows = _TIMEOUT_ADMIN.list_effective_capability_timeouts()
        provider_rows = _TIMEOUT_ADMIN.list_effective_provider_timeouts()
        recent_provider_metrics = _TIMEOUT_ADMIN.list_provider_metrics(root_capability_id, "", 100)
        recent_capability_metrics = _TIMEOUT_ADMIN.list_capability_metrics(root_capability_id, 20)
    except Exception:
        provider_rows = ()
        recent_provider_metrics = ()
        recent_capability_metrics = ()
    else:
        capability = next((row for row in capability_rows if row.get("capability_id") == root_capability_id), capability)
    provider_metrics_by_provider: dict[str, dict[str, object]] = {}
    for metric in recent_provider_metrics:
        provider = str(metric.get("provider", ""))
        if provider != "" and provider not in provider_metrics_by_provider:
            provider_metrics_by_provider[provider] = metric
    providers: list[dict[str, object]] = []
    for package_id in available_package_ids:
        policy = next((row for row in provider_rows if row.get("capability_id") == root_capability_id and row.get("provider") == package_id), None)
        if policy is None:
            policy = _default_provider_timeout_payload(root_capability_id, package_id)
        providers.append({**policy, "latest_metric": provider_metrics_by_provider.get(package_id, {})})
    return {
        "capability": capability,
        "providers": providers,
        "recent_provider_metrics": recent_provider_metrics,
        "recent_capability_metrics": recent_capability_metrics,
    }


def _default_capability_timeout_payload(capability_id: str) -> dict[str, object]:
    policy = default_capability_timeout_policy(capability_id)
    return {
        "capability_id": policy.capability_id,
        "default_timeout_seconds": policy.default_timeout_seconds,
        "min_timeout_seconds": policy.min_timeout_seconds,
        "max_timeout_seconds": policy.max_timeout_seconds,
        "sample_window_size": policy.sample_window_size,
        "min_sample_count": policy.min_sample_count,
        "effective_timeout_seconds": policy.default_timeout_seconds,
        "effective_source": "default",
        "sample_count": 0,
    }


def _default_provider_timeout_payload(capability_id: str, provider: str) -> dict[str, object]:
    policy = default_provider_timeout_policy(capability_id, provider)
    return {
        "capability_id": policy.capability_id,
        "provider": policy.provider,
        "default_timeout_seconds": policy.default_timeout_seconds,
        "min_timeout_seconds": policy.min_timeout_seconds,
        "max_timeout_seconds": policy.max_timeout_seconds,
        "sample_window_size": policy.sample_window_size,
        "min_sample_count": policy.min_sample_count,
        "effective_timeout_seconds": policy.default_timeout_seconds,
        "effective_source": "default",
        "sample_count": 0,
    }


def ttl_days_from_cache_policy(cache_policy: dict[str, object]) -> int:
    ttl_seconds = int(cache_policy.get("ttl_seconds", 0))
    if ttl_seconds == CACHE_NEVER_EXPIRE_TTL_SECONDS:
        return CACHE_NEVER_EXPIRE_TTL_SECONDS
    if ttl_seconds <= 0:
        return 0
    return (ttl_seconds + SECONDS_PER_DAY - 1) // SECONDS_PER_DAY


def _cache_enabled_by_ttl_seconds(ttl_seconds: int) -> bool:
    return ttl_seconds == CACHE_NEVER_EXPIRE_TTL_SECONDS or ttl_seconds > 0


def _ttl_seconds_from_days(ttl_days: int) -> int:
    if ttl_days == CACHE_NEVER_EXPIRE_TTL_SECONDS:
        return CACHE_NEVER_EXPIRE_TTL_SECONDS
    return ttl_days * SECONDS_PER_DAY


def cache_effective_for_capability(capability_id: str, ttl_days: int) -> bool:
    root_capability_id = get_capability_config_root(capability_id)
    try:
        capture_policy = get_capture_policy(root_capability_id)
        if bool(capture_policy["enabled"]):
            return True
    except Exception:
        pass
    return ttl_days == CACHE_NEVER_EXPIRE_TTL_SECONDS or ttl_days > 0


def _sync_cache_policy_for_capture(capability_id: str, capture_enabled: bool) -> None:
    root_capability_id = get_capability_config_root(capability_id)
    current_cache_policy = _cache_policy_payload(root_capability_id)
    ttl_seconds = int(current_cache_policy["ttl_seconds"])
    ttl_keeps_cache_enabled = _cache_enabled_by_ttl_seconds(ttl_seconds)
    cache_enabled = capture_enabled or ttl_keeps_cache_enabled
    _CACHE_ADMIN.update_policy(
        CachePolicyUpdate(
            capability_id=root_capability_id,
            enabled=cache_enabled,
            ttl_seconds=ttl_seconds,
            read_enabled=cache_enabled,
            write_enabled=cache_enabled,
        )
    )


def _capability_settings_row(
    capability_id: str,
    policies: dict[str, ContractPolicyOverride] | None = None,
    packages: tuple[object, ...] | None = None,
    api_doc_payloads_by_path: dict[str, dict[str, str]] | None = None,
) -> dict[str, object]:
    normalized_capability_id = get_capability_config_root(capability_id)
    active_policies = _all_policies_by_contract() if policies is None else policies
    visible_packages = _visible_manifests() if packages is None else packages
    policy = active_policies.get(normalized_capability_id)
    enabled_package_ids = set(_contract_enabled_package_ids(policy)) if policy is not None else set(_runtime().get_active_snapshot().list_enabled_package_ids())
    package_rows: list[dict[str, object]] = []
    available_package_ids: list[str] = []
    for manifest in visible_packages:
        supported = _package_supports_contract(manifest, normalized_capability_id)
        package_rows.append(
            {
                "package_id": manifest.package_id,
                "supported": supported,
                "enabled": supported and manifest.package_id in enabled_package_ids,
            }
        )
        if supported:
            available_package_ids.append(manifest.package_id)
    base_policy = get_contract_policy(normalized_capability_id)
    capability = get_capability_definition(normalized_capability_id)
    api_doc_payloads = _api_doc_payload_by_path() if api_doc_payloads_by_path is None else api_doc_payloads_by_path
    cache_policy = _cache_policy_payload(normalized_capability_id)
    ttl_days = ttl_days_from_cache_policy(cache_policy)
    cache_effective = cache_effective_for_capability(normalized_capability_id, ttl_days)
    visible_cache_policy = dict(cache_policy)
    visible_cache_policy["enabled"] = cache_effective
    visible_cache_policy["read_enabled"] = cache_effective
    return {
        "capability_id": normalized_capability_id,
        "contract_name": normalized_capability_id,
        "api_paths": list(capability.api_paths),
        "api_docs": _api_doc_payloads(capability.api_paths, api_doc_payloads),
        "mode": "" if policy is None else policy.mode,
        "policy_managed": policy is not None,
        "result_shape": get_contract_result_shape(normalized_capability_id),
        "merge_strategy": base_policy.merge_strategy if policy is None else policy.merge_strategy,
        "allowed_merge_strategies": list(get_contract_allowed_merge_strategies(normalized_capability_id)),
        "stage_namespace": list(base_policy.stage_namespace),
        "available_packages": available_package_ids,
        "enabled_packages": [item["package_id"] for item in package_rows if item["enabled"]],
        "store": {
            "enabled": capability.store_enabled,
            "freshness_seconds": capability.freshness_seconds,
        },
        "ttl_days": ttl_days,
        "cache_effective": cache_effective,
        "cache_policy": visible_cache_policy,
        "timeout_policy": _timeout_policy_payload(normalized_capability_id, available_package_ids),
        "packages": package_rows,
    }


def _filter_source_instance_counts(
    summary: dict[str, object],
    profile_id: str,
    contract_name: str,
    package_id: str,
    source_instance_id: str,
    offset: int,
    limit: int,
) -> dict[str, object]:
    capability_id = get_capability_config_root(contract_name) if contract_name != "" else ""
    counts = summary.get("source_instance_counts", {})
    rows = list(counts.values()) if isinstance(counts, dict) else []
    filtered_rows: list[dict[str, object]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if profile_id != "" and row.get("profile_id") != profile_id:
            continue
        if capability_id != "" and get_capability_config_root(str(row.get("contract_name", ""))) != capability_id:
            continue
        if package_id != "" and row.get("package_id") != package_id:
            continue
        if source_instance_id != "" and row.get("source_instance_id") != source_instance_id:
            continue
        row = dict(row)
        row["capability_id"] = get_capability_config_root(str(row.get("contract_name", "")))
        filtered_rows.append(row)
    actual_limit = max(1, min(limit, 500))
    actual_offset = max(0, offset)
    return {
        "total": len(filtered_rows),
        "offset": actual_offset,
        "limit": actual_limit,
        "items": filtered_rows[actual_offset:actual_offset + actual_limit],
    }


def _record_admin_change(action: str, target: str, payload: dict[str, object]) -> None:
    record_provider_event(
        "admin.runtime",
        "markethub_admin",
        "changed",
        {
            "action": action,
            "target": target,
            **payload,
        },
    )


def list_source_packages() -> list[dict[str, object]]:
    return [_serialize_package(item) for item in _sort_manifests_by_priority(_visible_manifests())]


def refresh_source_packages() -> list[dict[str, object]]:
    unregistered = set(_unregistered_package_ids())
    packages = [_serialize_package(item) for item in _runtime().refresh_source_packages() if item.package_id not in unregistered]
    _record_admin_change("refresh_source_packages", "source_packages", {"package_count": len(packages)})
    return packages


def install_all_source_packages() -> list[dict[str, object]]:
    _runtime().install_all_packages()
    packages = refresh_source_packages()
    _record_admin_change("install_all_source_packages", "source_packages", {"package_count": len(packages)})
    return packages


def import_source_package(path_text: str) -> dict[str, object]:
    source_root = Path(path_text)
    if not source_root.is_dir():
        raise KeyError(f"鏈煡 source package 鐩綍: {path_text}")
    import_root, target_root = _copy_package_to_managed_root(source_root)
    imported_package_id = _read_manifest_package_id(target_root)
    candidate_package_ids = _candidate_package_ids(imported_package_id, target_root.name, source_root.name)
    _register_managed_import_root(import_root, candidate_package_ids)
    restored_package_ids = _restore_package_registration(candidate_package_ids)
    if restored_package_ids == ():
        _remove_unregistered_ids(candidate_package_ids)
    roots = _runtime().list_import_roots()
    packages = refresh_source_packages()
    _record_admin_change("import_source_package", "source_packages", {"path": path_text, "target_path": str(target_root), "restored_package_ids": list(restored_package_ids)})
    return {
        "import_roots": list(roots),
        "packages": packages,
    }


def import_uploaded_source_package(files: tuple[dict[str, str], ...]) -> dict[str, object]:
    if files == ():
        raise KeyError("涓婁紶鐩綍涓虹┖")
    managed_root = _managed_source_packages_root()
    managed_root.mkdir(parents=True, exist_ok=True)
    target_roots: list[Path] = []
    for file_payload in files:
        file_path = file_payload.get("path", "")
        content_base64 = file_payload.get("content_base64", "")
        parts = _safe_upload_parts(file_path)
        if not _is_uploaded_package_file(parts):
            continue
        try:
            target_root = _write_uploaded_file(managed_root, parts, base64.b64decode(content_base64, validate=True))
        except binascii.Error as exc:
            raise ValueError(f"涓婁紶鏂囦欢鍐呭涓嶆槸鍚堟硶 base64: {file_path}") from exc
        if target_root not in target_roots:
            target_roots.append(target_root)
    return _finish_imported_target_roots(tuple(target_roots))


def import_source_package_archive(filename: str, content_base64: str) -> dict[str, object]:
    if not filename.endswith(".zip"):
        raise ValueError("只支持 zip 格式的 source package 压缩包")
    try:
        archive_content = base64.b64decode(content_base64, validate=True)
    except binascii.Error as exc:
        raise ValueError("上传压缩包内容不是合法 base64") from exc
    upload_root = _managed_archive_upload_root() / datetime.now().strftime("archive-%Y%m%d%H%M%S%f")
    upload_root.mkdir(parents=True, exist_ok=False)
    target_roots: list[Path] = []
    try:
        archive_file = zipfile.ZipFile(BytesIO(archive_content))
    except zipfile.BadZipFile as exc:
        raise ValueError("上传内容不是合法 zip 压缩包") from exc
    with archive_file:
        for item in archive_file.infolist():
            if item.is_dir():
                continue
            parts = _safe_upload_parts(item.filename)
            if not _is_uploaded_package_file(parts):
                continue
            target_root = _write_uploaded_file(upload_root, parts, archive_file.read(item))
            if target_root not in target_roots:
                target_roots.append(target_root)
    return _finish_imported_target_roots(tuple(target_roots))


def unregister_source_package(package_id: str) -> dict[str, object]:
    package = get_source_package(package_id)
    unregistered = tuple((*_unregistered_package_ids(), package_id))
    _save_unregistered_package_ids(unregistered)
    removed_instance_ids: list[str] = []
    for instance in _runtime().list_source_instances():
        if instance.package_id != package_id:
            continue
        _runtime().update_source_instance_enabled(instance.instance_id, False)
        removed_instance_ids.append(instance.instance_id)
    for policy in list_contract_policy_overrides():
        source_order = tuple(source_id for source_id in policy["source_order"] if source_id not in removed_instance_ids and source_id != package_id)
        save_contract_policy_override(str(policy["contract_name"]), str(policy["mode"]), source_order, str(policy["merge_strategy"]))
    publish_runtime_profile("Console Package Unregister", f"鍙栨秷娉ㄥ唽 {package_id}")
    _record_admin_change("unregister_source_package", package_id, {})
    return {
        "package_id": package_id,
        "unregistered": True,
        "package": package,
    }


def get_source_package(package_id: str) -> dict[str, object]:
    for manifest in _visible_manifests():
        if manifest.package_id == package_id:
            return _serialize_package(manifest)
    raise KeyError(f"鏈煡 source package: {package_id}")


def get_source_package_health(package_id: str) -> dict[str, object]:
    get_source_package(package_id)
    return _runtime().get_package_health(package_id).to_dict()


def list_source_instances() -> list[dict[str, object]]:
    return [_serialize_instance(item) for item in _runtime().list_source_instances()]


def list_warmup_capabilities() -> list[str]:
    return list(list_contract_names())


def save_source_package_order(package_ids: tuple[str, ...], openapi_schema: dict[str, object] | None = None) -> dict[str, object]:
    ordered_package_ids = _validate_source_package_order(package_ids)
    packages = {item.package_id: item for item in _visible_manifests()}
    package_priority = {package_id: index + 1 for index, package_id in enumerate(ordered_package_ids)}
    grouped_instances = _instances_by_package()
    for package_id, instances in grouped_instances.items():
        priority_base = package_priority.get(package_id)
        if priority_base is None:
            continue
        for index, instance in enumerate(instances):
            _runtime().save_source_instance(replace(instance, priority=priority_base * 100 + index))
    package_to_instance = _instance_package_index()
    policies = _all_policies_by_contract()
    changed_contracts: list[str] = []
    for capability_id, policy in policies.items():
        supported_package_ids: list[str] = []
        for package_id in ordered_package_ids:
            manifest = packages.get(package_id)
            if manifest is not None and _package_supports_contract(manifest, capability_id):
                supported_package_ids.append(package_id)
        source_order = tuple(package_to_instance[package_id] for package_id in supported_package_ids if package_id in package_to_instance)
        save_contract_policy_override(capability_id, policy.mode, source_order, policy.merge_strategy)
        changed_contracts.append(capability_id)
    profile = publish_runtime_profile("Console Source Package Order", "按 Source Packages 顺序重建 provider 优先级")
    _record_admin_change(
        "save_source_package_order",
        "source_packages",
        {"package_ids": list(ordered_package_ids), "contracts": changed_contracts, "profile_id": str(profile["profile_id"])},
    )
    return {
        "package_ids": list(ordered_package_ids),
        "packages": list_source_packages(),
        "source_instances": list_source_instances(),
        "matrix": get_contract_matrix(openapi_schema),
        "profile": profile,
    }


def get_source_instance_secret_value(instance_id: str, secret_field: str) -> dict[str, str]:
    instance = next((item for item in _runtime().list_source_instances() if item.instance_id == instance_id), None)
    if instance is None:
        raise KeyError(f"未知 source instance: {instance_id}")
    return {
        "instance_id": instance.instance_id,
        "secret_field": secret_field,
        "secret_value": instance.secret_values.get(secret_field, ""),
    }


def _merge_masked_secret_values(
    instance_id: str,
    package_id: str,
    secret_values: dict[str, str],
) -> dict[str, str]:
    current_instance = next((item for item in _runtime().list_source_instances() if item.instance_id == instance_id), None)
    if current_instance is None or current_instance.package_id != package_id:
        return secret_values
    merged = dict(secret_values)
    for field_name, field_value in merged.items():
        if field_value == "***":
            merged[field_name] = current_instance.secret_values.get(field_name, "")
    return merged


def save_source_instance(
    instance_id: str,
    package_id: str,
    display_name: str,
    enabled: bool,
    priority: int,
    timeout_seconds: int | None,
    config_values: dict[str, str],
    secret_values: dict[str, str],
    tags: tuple[str, ...],
) -> dict[str, object]:
    resolved_secret_values = _merge_masked_secret_values(instance_id, package_id, secret_values)
    instance = SourceInstanceConfig(
        instance_id=instance_id,
        package_id=package_id,
        display_name=display_name,
        enabled=enabled,
        priority=priority,
        timeout_seconds=timeout_seconds,
        config_values=config_values,
        secret_values=resolved_secret_values,
        tags=tags,
    )
    saved = _runtime().save_source_instance(instance)
    _record_admin_change("save_source_instance", instance_id, {"package_id": package_id})
    return _serialize_instance(saved)


def set_source_instance_enabled(instance_id: str, enabled: bool) -> dict[str, object]:
    updated = _runtime().update_source_instance_enabled(instance_id, enabled)
    _record_admin_change("set_source_instance_enabled", instance_id, {"enabled": enabled})
    return _serialize_instance(updated)


def delete_source_instance(instance_id: str) -> dict[str, object]:
    _runtime().delete_source_instance(instance_id)
    _record_admin_change("delete_source_instance", instance_id, {})
    return {"instance_id": instance_id, "deleted": True}


def list_runtime_profiles() -> list[dict[str, object]]:
    return [_serialize_profile(item) for item in _runtime().list_profiles()]


def validate_runtime_profile_draft() -> dict[str, object]:
    return _runtime().validate_draft_profile()


def diff_runtime_profile_draft() -> dict[str, object]:
    return _runtime().diff_draft_profile()


def publish_runtime_profile(display_name: str, note: str) -> dict[str, object]:
    profile = _runtime().publish_profile(display_name, note)
    _record_admin_change("publish_runtime_profile", profile.profile_id, {"version": profile.version})
    return _serialize_profile(profile)


def rollback_runtime_profile(profile_id: str) -> dict[str, object]:
    profile = _runtime().rollback_profile(profile_id)
    _record_admin_change("rollback_runtime_profile", profile.profile_id, {"version": profile.version})
    return _serialize_profile(profile)


def list_contract_policy_overrides() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for payload in _all_policies_by_contract().values():
        rows.append(_serialize_policy(payload))
    return rows


def save_contract_policy_override(contract_name: str, mode: str, source_order: tuple[str, ...], merge_strategy: str = "") -> dict[str, object]:
    capability_id = get_capability_config_root(contract_name)
    base_policy = get_contract_policy(capability_id)
    actual_merge_strategy = merge_strategy if merge_strategy != "" else base_policy.merge_strategy
    policy = ContractPolicyOverride(contract_name=capability_id, mode=mode, source_order=source_order, merge_strategy=actual_merge_strategy)
    saved = _runtime().save_draft_policy(policy)
    _record_admin_change("save_contract_policy_override", capability_id, {"mode": mode, "source_order": list(source_order), "merge_strategy": actual_merge_strategy})
    return _serialize_policy(saved)


def get_contract_matrix(openapi_schema: dict[str, object] | None = None) -> dict[str, object]:
    packages = _sort_manifests_by_priority(_visible_manifests())
    policies = _all_policies_by_contract()
    api_doc_payloads_by_path = _api_doc_payload_by_path(openapi_schema)
    rows = [_capability_settings_row(contract_name, policies, packages, api_doc_payloads_by_path) for contract_name in list_contract_names()]
    return {
        "packages": [_serialize_package(item) for item in packages],
        "capabilities": rows,
        "contracts": rows,
        "merge_strategies": list(list_merge_strategies()),
    }


def get_capability_settings(capability_id: str) -> dict[str, object]:
    return _capability_settings_row(capability_id)


def save_capability_settings(
    capability_id: str,
    merge_strategy: str,
    ttl_days: int | None,
    cache_enabled: bool | None = None,
) -> dict[str, object]:
    normalized_capability_id = get_capability_config_root(capability_id)
    policy = _all_policies_by_contract().get(normalized_capability_id)
    if policy is not None:
        actual_merge_strategy = merge_strategy if merge_strategy != "" else policy.merge_strategy
        save_contract_policy_override(normalized_capability_id, policy.mode, policy.source_order, actual_merge_strategy)
        publish_runtime_profile("Console Capability Settings", f"更新 {normalized_capability_id} 配置")
    current_cache_policy = _cache_policy_payload(normalized_capability_id)
    actual_ttl_days = _resolve_ttl_days(ttl_days, cache_enabled, current_cache_policy)
    actual_cache_ttl_seconds = _ttl_seconds_from_days(actual_ttl_days)
    try:
        capture_policy = get_capture_policy(normalized_capability_id)
        capture_enabled = bool(capture_policy["enabled"])
    except Exception:
        capture_enabled = False
    ttl_keeps_cache_enabled = _cache_enabled_by_ttl_seconds(actual_cache_ttl_seconds)
    actual_cache_enabled = capture_enabled or ttl_keeps_cache_enabled
    _CACHE_ADMIN.update_policy(
        CachePolicyUpdate(
            capability_id=normalized_capability_id,
            enabled=actual_cache_enabled,
            ttl_seconds=actual_cache_ttl_seconds,
            read_enabled=actual_cache_enabled,
            write_enabled=actual_cache_enabled,
        )
    )
    _record_admin_change(
        "save_capability_settings",
        normalized_capability_id,
        {
            "merge_strategy": merge_strategy,
            "ttl_days": actual_ttl_days,
            "cache_effective": actual_cache_enabled,
            "cache_ttl_seconds": actual_cache_ttl_seconds,
        },
    )
    return get_capability_settings(normalized_capability_id)


def _resolve_ttl_days(ttl_days: int | None, cache_enabled: bool | None, current_cache_policy: dict[str, object]) -> int:
    if ttl_days is not None:
        return ttl_days
    if cache_enabled is None:
        return ttl_days_from_cache_policy(current_cache_policy)
    if not cache_enabled:
        return 0
    current_ttl_days = ttl_days_from_cache_policy(current_cache_policy)
    if current_ttl_days == CACHE_NEVER_EXPIRE_TTL_SECONDS or current_ttl_days > 0:
        return current_ttl_days
    capability_id = str(current_cache_policy["capability_id"])
    policy_default = get_capability_update_policy_default(capability_id)
    if policy_default.cache_ttl_days == CACHE_NEVER_EXPIRE_TTL_SECONDS or policy_default.cache_ttl_days > 0:
        return policy_default.cache_ttl_days
    return DEFAULT_TTL_DAYS


def list_capture_policies() -> list[dict[str, object]]:
    return list(_capture_admin().list_policies())


def list_capture_overview() -> list[dict[str, object]]:
    return list(_capture_admin().list_overview())


def get_capture_policy(capability_id: str) -> dict[str, object]:
    return _capture_admin().get_policy(get_capability_config_root(capability_id))


def save_capture_policy(capability_id: str, payload: dict[str, object]) -> dict[str, object]:
    normalized_capability_id = get_capability_config_root(capability_id)
    current = get_capture_policy(normalized_capability_id)
    schedule = _fixed_capture_schedule(payload, current)
    updated = _capture_admin().update_policy(
        CapturePolicyPayload(
            capability_id=normalized_capability_id,
            enabled=schedule["enabled"],
            cadence=schedule["cadence"],
            run_time=_time_from_text(str(payload.get("run_time", current["run_time"]))),
            timezone=str(payload.get("timezone", current["timezone"])),
            weekday=schedule["weekday"],
            month=schedule["month"],
            month_day=schedule["month_day"],
            scope_profile=str(payload.get("scope_profile", current["scope_profile"])),
            window_count=int(payload.get("window_count", current["window_count"])),
            batch_size=int(payload.get("batch_size", current["batch_size"])),
            notes=str(payload.get("notes", current["notes"])),
        )
    )
    _sync_cache_policy_for_capture(normalized_capability_id, bool(schedule["enabled"]))
    return updated


def _fixed_capture_schedule(payload: dict[str, object], current: dict[str, object]) -> dict[str, object]:
    enabled = bool(payload.get("enabled", current["enabled"]))
    cadence = str(payload.get("cadence", current["cadence"]))
    if not enabled:
        return {"enabled": False, "cadence": cadence, "weekday": None, "month": None, "month_day": None}
    if cadence == "weekly":
        return {"enabled": True, "cadence": "weekly", "weekday": 6, "month": None, "month_day": None}
    if cadence == "monthly":
        return {"enabled": True, "cadence": "monthly", "weekday": None, "month": None, "month_day": 31}
    if cadence == "yearly":
        return {"enabled": True, "cadence": "yearly", "weekday": None, "month": 12, "month_day": 31}
    return {"enabled": True, "cadence": cadence, "weekday": None, "month": None, "month_day": None}


def list_capture_runs(capability_id: str = "", status: str = "", limit: int = 100) -> list[dict[str, object]]:
    root_capability_id = "" if capability_id == "" else get_capability_config_root(capability_id)
    return list(_capture_admin().list_runs(root_capability_id, status, limit))


def list_capture_gaps(capability_id: str = "", status: str = "", limit: int = 500) -> list[dict[str, object]]:
    root_capability_id = "" if capability_id == "" else get_capability_config_root(capability_id)
    return list(_capture_admin().list_gaps(root_capability_id, status, limit))


def audit_intraday_capture_gaps(window_count: int = 30) -> dict[str, object]:
    return run_with_memory_log(
        "capture.audit_intraday_gaps",
        {"window_count": window_count},
        lambda: _capture_admin().audit_intraday_gaps(window_count),
    )


def retry_intraday_capture_gaps(window_count: int = 30) -> dict[str, object]:
    return run_with_memory_log(
        "capture.retry_intraday_gaps",
        {"window_count": window_count},
        lambda: _capture_admin().retry_intraday_gaps(window_count),
    )


def run_capture(capability_id: str) -> dict[str, object]:
    capture_admin = _capture_admin()
    root_capability_id = get_capability_config_root(capability_id)
    result = run_with_memory_log("capture.run_one", {"capability_id": root_capability_id}, lambda: capture_admin.run_capture(root_capability_id))
    _finalize_capture_read_models((result,))
    return result




def resume_capture_checkpoint(capability_id: str, source_run_id: int) -> dict[str, object]:
    capture_admin = _capture_admin()
    root_capability_id = get_capability_config_root(capability_id)
    result = run_with_memory_log(
        "capture.resume_checkpoint",
        {"capability_id": root_capability_id, "source_run_id": source_run_id},
        lambda: capture_admin.resume_capture_checkpoint(root_capability_id, source_run_id),
    )
    _finalize_capture_read_models((result,))
    return result


def resume_future_1m_coverage_backfill(
    max_groups: int = 8,
    statement_timeout_seconds: int = 120,
) -> dict[str, object]:
    """Run a bounded, restartable coverage repair outside capture initialization."""
    return run_with_memory_log(
        "futures.coverage_backfill",
        {
            "max_groups": max_groups,
            "statement_timeout_seconds": statement_timeout_seconds,
            "checkpoint": "fact.future_bar_1m_coverage",
        },
        lambda: _resume_future_1m_coverage_backfill(max_groups, statement_timeout_seconds),
    )


_REPAIR_DATASET_CAPABILITIES = {
    "stock_daily_1d": "stocks.quotes.daily",
    "stock_bar_1m": "stocks.quotes.intraday",
    "index_daily_1d": "indexes.quotes.daily",
    "future_bar_1m": "futures.quotes.main_continuous.1m",
    "future_contract_reference": "futures.contracts.catalog",
    "concept_daily_1d": "concepts.quotes.daily",
}

_FUTURE_1M_REPAIR_CAPABILITIES = {
    "back_adjusted_continuous": "futures.quotes.back_adjusted_continuous.1m",
    "main_continuous": "futures.quotes.main_continuous.1m",
}


def _repair_capability_id(dataset_id: str, scope: dict[str, object]) -> str:
    if dataset_id == "future_bar_1m":
        if set(scope) != {"repair_registry_id"} or not str(scope.get("repair_registry_id", "")).strip():
            raise ValueError("future_bar_1m repair scope must contain only repair_registry_id")
        return _FUTURE_1M_REPAIR_CAPABILITIES["back_adjusted_continuous"]
    capability_id = _REPAIR_DATASET_CAPABILITIES.get(dataset_id)
    if capability_id is None:
        raise ValueError(f"数据集不支持自动 repair: {dataset_id}")
    return capability_id


def run_data_repair(dataset_id: str, dataset_version: str, scope: dict[str, object]) -> dict[str, object]:
    capability_id = _repair_capability_id(dataset_id, scope)
    normalized_scope = _normalize_repair_scope(dataset_id, scope)
    repair_baseline = dataset_version
    if dataset_id == "future_contract_reference":
        # A catalog repair must name the current generation it intends to replace.
        # Empty input is expanded server-side; a stale client-supplied value fails
        # closed via DATASET_VERSION_STALE rather than bypassing capture idempotency.
        repair_baseline = require_dataset_version(dataset_id, dataset_version)
    repair_arguments: tuple[object, ...] = (capability_id, normalized_scope, repair_baseline)
    if dataset_id == "future_contract_reference":
        repair_arguments = (*repair_arguments,)
    result = run_with_memory_log(
        "capture.run_repair",
        {"dataset_id": dataset_id, "dataset_version": repair_baseline},
        lambda: _run_repair_with_optional_catalog_cas(dataset_id, repair_arguments, repair_baseline),
    )
    publication: dict[str, object] = {}
    if dataset_id == "future_contract_reference" and str(result.get("status", "")) == "success":
        result_detail = result.get("detail_json", {})
        result_publication = result_detail.get("publication", {}) if isinstance(result_detail, dict) else {}
        expected_snapshot_id = str(result_publication.get("snapshot_id", "")) if isinstance(result_publication, dict) else ""
        publication = finalize_future_contract_reference_state(
            bool(normalized_scope["include_expired"]), expected_snapshot_id
        )
        publication = {
            **(result_publication if isinstance(result_publication, dict) else {}),
            **publication,
            "catalog_dataset_version": str(publication["dataset_version"]),
            "content_checksum": str(publication["checksum_sha256"]),
        }
        persisted_run = _capture_admin().finalize_catalog_repair_publication(int(result["id"]), publication)
        persisted_detail = persisted_run.get("detail_json", {})
        if not isinstance(persisted_detail, dict) or not isinstance(persisted_detail.get("publication"), dict):
            raise RuntimeError("QuoteMux 未持久化 catalog repair publication evidence")
        publication = persisted_detail["publication"]
    else:
        _finalize_capture_read_models((result,))
    actual_version = str(publication.get("dataset_version", repair_baseline))
    return {
        **result,
        "repair_task_id": int(result["id"]),
        "dataset_id": dataset_id,
        "dataset_version": actual_version,
        "publication": publication,
    }


def _run_repair_with_optional_catalog_cas(dataset_id: str, arguments: tuple[object, ...], repair_baseline: str) -> dict[str, object]:
    if dataset_id == "future_contract_reference":
        return _capture_admin().run_repair(
            *arguments,
            locked_precondition=lambda: require_dataset_version(dataset_id, repair_baseline),
        )
    return _capture_admin().run_repair(*arguments)


def _normalize_repair_scope(dataset_id: str, scope: dict[str, object]) -> dict[str, object]:
    """Keep the persisted catalog capture scope canonical and idempotent."""
    if dataset_id != "future_contract_reference":
        return scope
    codes = scope.get("codes", [])
    if codes != []:
        raise ValueError("future_contract_reference repair 只支持 codes=[] 的完整国内活跃合约快照")
    include_expired = scope.get("include_expired", False)
    if not isinstance(include_expired, bool):
        raise ValueError("future_contract_reference repair scope.include_expired 必须是布尔值")
    return {"codes": codes, "include_expired": include_expired}


def get_data_repair(repair_task_id: int) -> dict[str, object]:
    result = _capture_admin().get_repair_run(repair_task_id)
    detail = result.get("detail_json", {})
    detail = detail if isinstance(detail, dict) else {}
    capability_id = str(result.get("capability_id", ""))
    dataset_id = next(
        (
            dataset
            for dataset, capability in _REPAIR_DATASET_CAPABILITIES.items()
            if capability == capability_id
        ),
        "future_bar_1m" if capability_id in _FUTURE_1M_REPAIR_CAPABILITIES.values() else "",
    )
    # A historical repair must never be relabelled with a later current pointer.
    # QuoteMux persists the capture's publication evidence in detail_json; old
    # records created before that contract intentionally return no evidence.
    publication_value = detail.get("publication", {})
    publication = publication_value if isinstance(publication_value, dict) else {}
    if publication:
        publication = {
            **publication,
            "dataset_version": str(publication.get("dataset_version", publication.get("catalog_dataset_version", ""))),
            "checksum_sha256": str(publication.get("checksum_sha256", publication.get("content_checksum", ""))),
        }
    return {
        **result,
        "repair_task_id": repair_task_id,
        "dataset_id": dataset_id,
        "dataset_version": str(publication.get("dataset_version", detail.get("repair_dataset_version", ""))),
        "publication": publication,
    }


def run_due_captures(due_owner: str = "") -> list[dict[str, object]]:
    capture_admin = _capture_admin()
    dispatch = capture_admin.run_due_captures
    if due_owner:
        dispatch = partial(dispatch, due_owner=due_owner)
    results = list(run_with_memory_log("capture.run_due", {"source": "admin_runtime"}, dispatch))
    _finalize_capture_read_models(results)
    return results


def get_due_concept_quote_run(run_id: int, due_owner: str) -> dict[str, object] | None:
    return _capture_admin().get_due_concept_quote_run(run_id, due_owner)


def _finalize_capture_read_models(results: tuple[dict[str, object], ...] | list[dict[str, object]]) -> None:
    for result in results:
        if str(result.get("status", "")) != "success":
            continue
        capability_id = get_capability_config_root(str(result.get("capability_id", "")))
        if capability_id == "stocks.quotes.daily":
            # Daily-window is fail-closed on the coverage read model.  A
            # successful daily capture or repair must therefore materialize
            # the corresponding coverage state before callers can observe the
            # new dataset version.
            result["read_model_finalization"] = {
                "stock_daily_coverage": ensure_current_stock_daily_coverage(),
            }
            continue
        if capability_id == "stocks.quotes.intraday":
            finalize_stock_1m_daily_coverage_state()
            return
        if capability_id == "futures.quotes.main_continuous.1m":
            try:
                completeness = carry_forward_current_back_adjusted_completeness()
                if completeness.get("outcome") == "rebuild_pending":
                    completeness = process_next_futures_1m_completeness_rebuild()
            except Exception as exc:
                completeness = {
                    "outcome": "failed_closed",
                    "reason": "completeness_finalization_error",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "next_action": {"action": "retry_completeness_finalization"},
                }
            result["read_model_finalization"] = {"future_1m_completeness": completeness}
            return
        if capability_id == "futures.contracts.catalog":
            finalize_future_contract_reference_state()


def _time_from_text(value: str):
    from datetime import time

    parts = value.split(":")
    if len(parts) == 2:
        return time(int(parts[0]), int(parts[1]))
    return time(int(parts[0]), int(parts[1]), int(parts[2]))


def _is_empty_dataframe(frame: pd.DataFrame) -> bool:
    return frame.empty


def _datetime_from_value(value: object) -> datetime:
    return pd.Timestamp(value).to_pydatetime()


def _serialize_datetime(value: object) -> str:
    if value is None:
        return ''
    if pd.isna(value):
        return ''
    if isinstance(value, datetime):
        return value.strftime('%Y-%m-%d %H:%M:%S')
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp):
        return ''
    return timestamp.strftime('%Y-%m-%d %H:%M:%S')


def _ensure_warmup_schema() -> bool:
    global _WARMUP_SCHEMA_ERROR, _WARMUP_SCHEMA_FAILED, _WARMUP_SCHEMA_READY
    if _WARMUP_SCHEMA_READY:
        return True
    with _WARMUP_SCHEMA_LOCK:
        if _WARMUP_SCHEMA_READY:
            return True
        # A failed attempt can be caused by a temporary connection or pool
        # outage.  Keep the diagnostic flag, but allow the next request to
        # retry instead of permanently disabling the warmup API for this
        # process.
        _WARMUP_SCHEMA_ERROR = ''
        for position, statement in enumerate(WARMUP_SCHEMA_SQL, start=1):
            try:
                statement_ok = execute_sql(statement)
            except Exception as exc:
                statement_ok = False
                _WARMUP_SCHEMA_ERROR = f'warmup schema DDL {position}/{len(WARMUP_SCHEMA_SQL)} raised {type(exc).__name__}: {exc}'
            if not statement_ok:
                if _WARMUP_SCHEMA_ERROR == '':
                    _WARMUP_SCHEMA_ERROR = f'warmup schema DDL {position}/{len(WARMUP_SCHEMA_SQL)} returned false'
                _WARMUP_SCHEMA_FAILED = True
                return False
        _WARMUP_SCHEMA_READY = True
        _WARMUP_SCHEMA_FAILED = False
        _WARMUP_SCHEMA_ERROR = ''
        return True


def _warmup_schema_failure_message() -> str:
    return _WARMUP_SCHEMA_ERROR or 'warmup schema 初始化失败'


def _normalize_warmup_capability_ids(capability_ids: tuple[str, ...]) -> tuple[str, ...]:
    normalized_ids: list[str] = []
    for capability_id in capability_ids:
        root_capability_id = get_capability_config_root(capability_id)
        get_capability_definition(root_capability_id)
        if root_capability_id not in normalized_ids:
            normalized_ids.append(root_capability_id)
    if normalized_ids == []:
        raise ValueError('capability_ids 不能为空')
    return tuple(normalized_ids)


def _warmup_task_rows(limit: int = 50) -> list[dict[str, object]]:
    if not _ensure_warmup_schema():
        return []
    frame = query_dataframe(
        'select task_id, status, created_at, started_at, finished_at, error_message from admin_warmup_tasks order by created_at desc limit %s',
        (max(1, min(limit, 200)),),
    )
    if _is_empty_dataframe(frame):
        return []
    return [dict(row) for row in frame.to_dict('records')]


def _warmup_item_rows(task_id: str) -> list[dict[str, object]]:
    if not _ensure_warmup_schema():
        return []
    frame = query_dataframe(
        'select task_id, position, capability_id, status, capture_run_id, started_at, finished_at, error_message, detail_json from admin_warmup_items where task_id = %s order by position asc',
        (task_id,),
    )
    if _is_empty_dataframe(frame):
        return []
    return [dict(row) for row in frame.to_dict('records')]


def _warmup_summary_payload(task_row: dict[str, object], item_rows: list[dict[str, object]]) -> dict[str, object]:
    success_count = sum(1 for item in item_rows if str(item['status']) == WARMUP_ITEM_STATUS_SUCCESS)
    failed_count = sum(1 for item in item_rows if str(item['status']) == WARMUP_ITEM_STATUS_FAILED)
    skipped_count = sum(1 for item in item_rows if str(item['status']) == WARMUP_ITEM_STATUS_SKIPPED)
    finished_count = sum(1 for item in item_rows if str(item['status']) in WARMUP_FINISHED_ITEM_STATUSES)
    current_capability_id = ''
    for item in item_rows:
        if str(item['status']) == WARMUP_ITEM_STATUS_RUNNING:
            current_capability_id = str(item['capability_id'])
            break
    if current_capability_id == '':
        for item in item_rows:
            if str(item['status']) == WARMUP_ITEM_STATUS_QUEUED:
                current_capability_id = str(item['capability_id'])
                break
    return {
        'task_id': str(task_row['task_id']),
        'status': str(task_row['status']),
        'created_at': _serialize_datetime(task_row.get('created_at')),
        'started_at': _serialize_datetime(task_row.get('started_at')),
        'finished_at': _serialize_datetime(task_row.get('finished_at')),
        'total_count': len(item_rows),
        'finished_count': finished_count,
        'success_count': success_count,
        'failed_count': failed_count,
        'skipped_count': skipped_count,
        'current_capability_id': current_capability_id,
        'error_message': str(task_row.get('error_message', '')),
    }


def _warmup_item_payload(item_row: dict[str, object]) -> dict[str, object]:
    detail_json = item_row['detail_json'] if isinstance(item_row.get('detail_json'), dict) else {}
    capture_run_id = item_row.get('capture_run_id')
    return {
        'task_id': str(item_row['task_id']),
        'position': int(item_row['position']),
        'capability_id': str(item_row['capability_id']),
        'status': str(item_row['status']),
        'capture_run_id': None if pd.isna(capture_run_id) else int(capture_run_id),
        'started_at': _serialize_datetime(item_row.get('started_at')),
        'finished_at': _serialize_datetime(item_row.get('finished_at')),
        'row_count': int(detail_json.get('row_count', 0)),
        'coverage_count': int(detail_json.get('coverage_count', 0)),
        'error_message': str(item_row.get('error_message', '')),
        'detail_json': detail_json,
    }


def list_warmup_tasks(limit: int = 50) -> list[dict[str, object]]:
    payloads: list[dict[str, object]] = []
    for task_row in _warmup_task_rows(limit):
        item_rows = _warmup_item_rows(str(task_row['task_id']))
        payloads.append(_warmup_summary_payload(task_row, item_rows))
    return payloads


def get_warmup_task(task_id: str) -> dict[str, object]:
    task_rows = [row for row in _warmup_task_rows(200) if str(row['task_id']) == task_id]
    if task_rows == []:
        raise KeyError(f'未知 warmup 任务: {task_id}')
    item_rows = _warmup_item_rows(task_id)
    payload = _warmup_summary_payload(task_rows[0], item_rows)
    payload['items'] = [_warmup_item_payload(item_row) for item_row in item_rows]
    return payload


def create_warmup_task(capability_ids: tuple[str, ...]) -> dict[str, object]:
    normalized_ids = _normalize_warmup_capability_ids(capability_ids)
    if not _ensure_warmup_schema():
        raise RuntimeError(_warmup_schema_failure_message())
    active_rows = query_dataframe(
        'select task_id from admin_warmup_tasks where status in (%s, %s) order by created_at desc limit 1',
        WARMUP_ACTIVE_TASK_STATUSES,
    )
    if not _is_empty_dataframe(active_rows):
        active_task_id = str(active_rows.iloc[0]['task_id'])
        raise RuntimeError(f'已有预热任务正在执行: {active_task_id}')
    task_id = str(uuid.uuid4())
    if not execute_sql('insert into admin_warmup_tasks (task_id, status) values (%s, %s)', (task_id, WARMUP_TASK_STATUS_QUEUED)):
        raise RuntimeError('预热任务创建失败')
    params = [(task_id, index + 1, capability_id, WARMUP_ITEM_STATUS_QUEUED) for index, capability_id in enumerate(normalized_ids)]
    if not execute_many('insert into admin_warmup_items (task_id, position, capability_id, status) values (%s, %s, %s, %s)', params):
        raise RuntimeError('预热任务明细创建失败')
    return get_warmup_task(task_id)


def run_warmup_task(task_id: str) -> dict[str, object]:
    if not _ensure_warmup_schema():
        raise RuntimeError(_warmup_schema_failure_message())
    with _WARMUP_RUNNER_LOCK:
        execute_sql(
            'update admin_warmup_tasks set status = %s, started_at = coalesce(started_at, now()), error_message = %s where task_id = %s and status = %s',
            (WARMUP_TASK_STATUS_RUNNING, '', task_id, WARMUP_TASK_STATUS_QUEUED),
        )
    task_failed = False
    task_error_message = ''
    for item_row in _warmup_item_rows(task_id):
        if str(item_row['status']) in WARMUP_FINISHED_ITEM_STATUSES:
            continue
        execute_sql(
            'update admin_warmup_items set status = %s, started_at = coalesce(started_at, now()), error_message = %s where task_id = %s and position = %s',
            (WARMUP_ITEM_STATUS_RUNNING, '', task_id, int(item_row['position'])),
        )
        try:
            root_capability_id = _ensure_warmup_capture_storage(str(item_row['capability_id']))
            capture_result = run_capture(root_capability_id)
            capture_status = str(capture_result.get('status', ''))
            item_status = WARMUP_ITEM_STATUS_SUCCESS if capture_status == 'success' else WARMUP_ITEM_STATUS_SKIPPED if capture_status == 'skipped' else WARMUP_ITEM_STATUS_FAILED
            detail_json = {
                'row_count': int(capture_result.get('row_count', 0)),
                'coverage_count': int(capture_result.get('coverage_count', 0)),
                'capture_status': capture_status,
                'capture_detail': capture_result.get('detail_json', {}) if isinstance(capture_result.get('detail_json'), dict) else {},
            }
            execute_sql(
                'update admin_warmup_items set status = %s, capture_run_id = %s, finished_at = now(), error_message = %s, detail_json = %s where task_id = %s and position = %s',
                (item_status, capture_result.get('id'), str(capture_result.get('error_message', '')), Jsonb(detail_json), task_id, int(item_row['position'])),
            )
            if item_status == WARMUP_ITEM_STATUS_FAILED:
                task_failed = True
                task_error_message = str(capture_result.get('error_message', ''))
                break
        except Exception as exc:
            execute_sql(
                'update admin_warmup_items set status = %s, finished_at = now(), error_message = %s, detail_json = %s where task_id = %s and position = %s',
                (WARMUP_ITEM_STATUS_FAILED, str(exc), Jsonb({'error': str(exc), 'error_type': type(exc).__name__}), task_id, int(item_row['position'])),
            )
            task_failed = True
            task_error_message = str(exc)
            break
    final_status = WARMUP_TASK_STATUS_FAILED if task_failed else WARMUP_TASK_STATUS_SUCCESS
    execute_sql(
        'update admin_warmup_tasks set status = %s, finished_at = now(), error_message = %s where task_id = %s',
        (final_status, task_error_message, task_id),
    )
    return get_warmup_task(task_id)


def save_contract_matrix(contracts: tuple[dict[str, object], ...]) -> dict[str, object]:
    packages = {item.package_id: item for item in _visible_manifests()}
    policies = _all_policies_by_contract()
    changed_contracts: list[str] = []
    for contract_payload in contracts:
        contract_name = str(contract_payload.get("capability_id", "") or contract_payload.get("contract_name", ""))
        capability_id = get_capability_config_root(contract_name)
        policy = policies.get(capability_id)
        if policy is None:
            continue
        package_ids_payload = contract_payload.get("enabled_package_ids", [])
        package_ids = tuple(str(item) for item in package_ids_payload) if isinstance(package_ids_payload, list) else ()
        merge_strategy = str(contract_payload.get("merge_strategy", ""))
        supported_package_ids: list[str] = []
        for package_id in package_ids:
            manifest = packages.get(package_id)
            if manifest is None:
                raise KeyError(f"鏈煡 source package: {package_id}")
            if not _package_supports_contract(manifest, capability_id):
                raise ValueError(f"{package_id} 涓嶆敮鎸?{contract_name}")
            supported_package_ids.append(package_id)
        source_order = _resolve_package_order_to_instances(tuple(supported_package_ids))
        save_contract_policy_override(capability_id, policy.mode, source_order, merge_strategy if merge_strategy != "" else policy.merge_strategy)
        changed_contracts.append(capability_id)
    publish_runtime_profile("Console Contract Matrix", "Console 淇濆瓨 Contract Matrix 鑷姩鍙戝竷")
    _record_admin_change("save_contract_matrix", "contract_policies", {"contracts": changed_contracts})
    return get_contract_matrix()


def get_runtime_health() -> dict[str, object]:
    instances = _runtime().list_source_instances()
    return {
        "active_profile": _runtime().get_active_snapshot().profile_id,
        "package_health": [item.to_dict() for item in _runtime().list_package_health()],
        "source_instances": [
            {
                "source_instance_id": item.instance_id,
                "package_id": item.package_id,
                "enabled": item.enabled,
                "status": "enabled" if item.enabled else "disabled",
            }
            for item in instances
        ],
        "provider_runtime": get_provider_metrics(),
        "fact_ref_availability": get_fact_ref_availability(),
    }


def get_runtime_audit(day_text: str = "", profile_id: str = "", contract_name: str = "", package_id: str = "", source_instance_id: str = "", offset: int = 0, limit: int = 100) -> dict[str, object]:
    summary = read_fallback_summary(day_text)
    return {
        "active_profile": _runtime().get_active_snapshot().profile_id,
        "fallback_summary": summary,
        "store_summary": summary.get("store_counts", {}),
        "source_instance_page": _filter_source_instance_counts(summary, profile_id, contract_name, package_id, source_instance_id, offset, limit),
    }


def get_runtime_report(day_text: str = "", profile_id: str = "", contract_name: str = "", package_id: str = "", source_instance_id: str = "", offset: int = 0, limit: int = 100) -> dict[str, object]:
    snapshot = _runtime().get_active_snapshot()
    summary = read_fallback_summary(day_text)
    return {
        "active_profile": snapshot.profile_id,
        "version": snapshot.version,
        "published_at": snapshot.published_at,
        "enabled_packages": list(snapshot.list_enabled_package_ids()),
        "draft_instances": list_source_instances(),
        "draft_policies": list_contract_policy_overrides(),
        "package_health": [item.to_dict() for item in _runtime().list_package_health()],
        "health": get_provider_metrics(),
        "audit": summary,
        "store_summary": summary.get("store_counts", {}),
        "capability_count": len(list_public_api_bindings()),
        "source_instance_page": _filter_source_instance_counts(summary, profile_id, contract_name, package_id, source_instance_id, offset, limit),
        "profile_transitions": list(_runtime().list_profile_transitions()),
    }

