from __future__ import annotations

from datetime import datetime

import anyio.to_thread
import logging
import threading
from collections.abc import Callable
from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field, StrictBool

from services import adj_factor_warmup, admin_runtime, stocks


router = APIRouter()
_DUE_OWNER_PATTERN = r"^due-owner\.[A-Za-z0-9]{10}$"
_LOGGER = logging.getLogger(__name__)


def _run_detached(task: Callable[[], object], name: str) -> None:
    """Run long admin work outside Starlette's request background-task drain.

    FastAPI ``BackgroundTasks`` are deliberately awaited by Uvicorn during
    shutdown. Capture and warmup jobs can legitimately outlive a release
    cutover, so keeping them in that request lifecycle can make a service
    impossible to stop. A daemon worker preserves the accepted-job contract
    while allowing systemd to stop the API cleanly.
    """
    def invoke() -> None:
        try:
            task()
        except Exception:
            _LOGGER.exception("detached admin task failed: %s", name)

    threading.Thread(target=invoke, name=name, daemon=True).start()


@router.get("/api/admin/futures-1m-completeness-rebuilds")
async def api_admin_futures_1m_completeness_rebuilds(
    limit: int = Query(50, ge=1, le=200),
) -> list[dict[str, object]]:
    return await anyio.to_thread.run_sync(admin_runtime.list_futures_1m_completeness_rebuilds, limit)


@router.get("/api/admin/futures-1m-completeness-rebuilds/health")
async def api_admin_futures_1m_completeness_rebuild_health() -> dict[str, object]:
    return await anyio.to_thread.run_sync(admin_runtime.get_futures_1m_completeness_rebuild_health)


@router.post("/api/admin/futures-1m-completeness-rebuilds/{rebuild_id}/retry")
async def api_admin_retry_futures_1m_completeness_rebuild(rebuild_id: int) -> dict[str, object]:
    try:
        return await anyio.to_thread.run_sync(admin_runtime.retry_futures_1m_completeness_rebuild, rebuild_id)
    except KeyError as exc:
        raise HTTPException(status_code=409, detail={
            "code": "FUTURES_1M_COMPLETENESS_REBUILD_NOT_RECOVERABLE",
            "message": str(exc),
        }) from exc


class SourceInstancePayload(BaseModel):
    instance_id: str
    package_id: str
    display_name: str
    enabled: StrictBool = False
    priority: int = 100
    timeout_seconds: int | None = None
    config_values: dict[str, str] = {}
    secret_values: dict[str, str] = {}
    tags: list[str] = []


class SourceInstanceEnabledPayload(BaseModel):
    enabled: StrictBool


class SourcePackageOrderPayload(BaseModel):
    package_ids: list[str]


class ImportSourcePackagePayload(BaseModel):
    path: str


class UploadedSourcePackageFilePayload(BaseModel):
    path: str
    content_base64: str


class ImportUploadedSourcePackagePayload(BaseModel):
    files: list[UploadedSourcePackageFilePayload]


class ImportSourcePackageArchivePayload(BaseModel):
    filename: str
    content_base64: str


class PublishProfilePayload(BaseModel):
    display_name: str = ""
    note: str = ""


class WarmupTaskCreatePayload(BaseModel):
    capability_ids: list[str]


class AdjFactorWarmupCreatePayload(BaseModel):
    start_date: str
    end_date: str
    base_date: str


class ContractPolicyPayload(BaseModel):
    mode: str
    source_order: list[str]
    merge_strategy: str = ""


class ContractMatrixContractPayload(BaseModel):
    capability_id: str = ""
    contract_name: str = ""
    enabled_package_ids: list[str]
    merge_strategy: str = ""


class ContractMatrixPayload(BaseModel):
    contracts: list[ContractMatrixContractPayload]



class CapabilitySettingsPayload(BaseModel):
    merge_strategy: str = ""
    ttl_days: int | None = Field(default=None, ge=-1)
    cache_enabled: bool | None = None


class CapturePolicyPayload(BaseModel):
    enabled: bool
    cadence: str
    run_time: str = "00:00:00"
    timezone: str = "Asia/Shanghai"
    weekday: int | None = None
    month: int | None = None
    month_day: int | None = None
    scope_profile: str
    window_count: int
    batch_size: int
    notes: str = ""


class DataRepairPayload(BaseModel):
    dataset_id: str
    dataset_version: str = ""
    scope: dict[str, object] = Field(default_factory=dict)


@router.get("/api/admin/source-packages")
async def api_admin_source_packages() -> list[dict[str, object]]:
    return admin_runtime.list_source_packages()


@router.post("/api/admin/source-packages/refresh")
async def api_admin_source_packages_refresh() -> list[dict[str, object]]:
    return admin_runtime.refresh_source_packages()


@router.post("/api/admin/source-packages/install-all")
async def api_admin_source_packages_install_all() -> list[dict[str, object]]:
    return admin_runtime.install_all_source_packages()


@router.put("/api/admin/source-packages/order")
async def api_admin_source_packages_order(payload: SourcePackageOrderPayload, request: Request) -> dict[str, object]:
    return admin_runtime.save_source_package_order(tuple(payload.package_ids), request.app.openapi())


@router.post("/api/admin/source-packages/import")
async def api_admin_source_packages_import(payload: ImportSourcePackagePayload) -> dict[str, object]:
    return admin_runtime.import_source_package(payload.path)


@router.post("/api/admin/source-packages/import-directory")
async def api_admin_source_packages_import_directory(payload: ImportUploadedSourcePackagePayload) -> dict[str, object]:
    files = tuple({"path": item.path, "content_base64": item.content_base64} for item in payload.files)
    return admin_runtime.import_uploaded_source_package(files)


@router.post("/api/admin/source-packages/import-archive")
async def api_admin_source_packages_import_archive(payload: ImportSourcePackageArchivePayload) -> dict[str, object]:
    return admin_runtime.import_source_package_archive(payload.filename, payload.content_base64)


@router.get("/api/admin/source-packages/{package_id}")
async def api_admin_source_package_detail(package_id: str) -> dict[str, object]:
    return admin_runtime.get_source_package(package_id)


@router.delete("/api/admin/source-packages/{package_id}")
async def api_admin_source_package_unregister(package_id: str) -> dict[str, object]:
    return admin_runtime.unregister_source_package(package_id)


@router.get("/api/admin/source-packages/{package_id}/health")
async def api_admin_source_package_health(package_id: str) -> dict[str, object]:
    return admin_runtime.get_source_package_health(package_id)


@router.get("/api/admin/source-instances")
async def api_admin_source_instances() -> list[dict[str, object]]:
    return admin_runtime.list_source_instances()


@router.get("/api/admin/warmup-capabilities")
async def api_admin_warmup_capabilities() -> list[str]:
    return admin_runtime.list_warmup_capabilities()


@router.get("/api/admin/source-instances/{instance_id}/secrets/{secret_field}")
async def api_admin_source_instance_secret_value(instance_id: str, secret_field: str) -> dict[str, str]:
    return admin_runtime.get_source_instance_secret_value(instance_id, secret_field)


@router.post("/api/admin/source-instances")
async def api_admin_source_instance_create(payload: SourceInstancePayload) -> dict[str, object]:
    return admin_runtime.save_source_instance(
        payload.instance_id,
        payload.package_id,
        payload.display_name,
        payload.enabled,
        payload.priority,
        payload.timeout_seconds,
        payload.config_values,
        payload.secret_values,
        tuple(payload.tags),
    )


@router.put("/api/admin/source-instances/{instance_id}")
async def api_admin_source_instance_update(instance_id: str, payload: SourceInstancePayload) -> dict[str, object]:
    return admin_runtime.save_source_instance(
        instance_id,
        payload.package_id,
        payload.display_name,
        payload.enabled,
        payload.priority,
        payload.timeout_seconds,
        payload.config_values,
        payload.secret_values,
        tuple(payload.tags),
    )


@router.post("/api/admin/source-instances/{instance_id}/enabled")
async def api_admin_source_instance_enabled(instance_id: str, payload: SourceInstanceEnabledPayload) -> dict[str, object]:
    return admin_runtime.set_source_instance_enabled(instance_id, payload.enabled)


@router.delete("/api/admin/source-instances/{instance_id}")
async def api_admin_source_instance_delete(instance_id: str) -> dict[str, object]:
    return admin_runtime.delete_source_instance(instance_id)


@router.get("/api/admin/runtime-profiles")
async def api_admin_runtime_profiles() -> list[dict[str, object]]:
    return admin_runtime.list_runtime_profiles()


@router.get("/api/admin/runtime-profiles/draft/validate")
async def api_admin_runtime_profiles_draft_validate() -> dict[str, object]:
    return admin_runtime.validate_runtime_profile_draft()


@router.get("/api/admin/runtime-profiles/draft/diff")
async def api_admin_runtime_profiles_draft_diff() -> dict[str, object]:
    return admin_runtime.diff_runtime_profile_draft()


@router.post("/api/admin/runtime-profiles/publish")
async def api_admin_runtime_profiles_publish(payload: PublishProfilePayload) -> dict[str, object]:
    return admin_runtime.publish_runtime_profile(payload.display_name, payload.note)


@router.post("/api/admin/runtime-profiles/{profile_id}/rollback")
async def api_admin_runtime_profiles_rollback(profile_id: str) -> dict[str, object]:
    return admin_runtime.rollback_runtime_profile(profile_id)


@router.get("/api/admin/capability-policies")
async def api_admin_contract_policies() -> list[dict[str, object]]:
    return admin_runtime.list_contract_policy_overrides()


@router.put("/api/admin/capability-policies/{contract_name}")
async def api_admin_contract_policy_update(contract_name: str, payload: ContractPolicyPayload) -> dict[str, object]:
    return admin_runtime.save_contract_policy_override(contract_name, payload.mode, tuple(payload.source_order), payload.merge_strategy)


@router.get("/api/admin/capability-matrix")
async def api_admin_contract_matrix(request: Request) -> dict[str, object]:
    return admin_runtime.get_contract_matrix(request.app.openapi())


@router.put("/api/admin/capability-matrix")
async def api_admin_contract_matrix_update(payload: ContractMatrixPayload) -> dict[str, object]:
    contracts = tuple(
        {
            "capability_id": item.capability_id,
            "contract_name": item.contract_name,
            "enabled_package_ids": item.enabled_package_ids,
            "merge_strategy": item.merge_strategy,
        }
        for item in payload.contracts
    )
    return admin_runtime.save_contract_matrix(contracts)


@router.get("/api/admin/capability-settings/{capability_id}")
async def api_admin_capability_settings(capability_id: str) -> dict[str, object]:
    return admin_runtime.get_capability_settings(capability_id)


@router.put("/api/admin/capability-settings/{capability_id}")
async def api_admin_capability_settings_update(capability_id: str, payload: CapabilitySettingsPayload) -> dict[str, object]:
    return admin_runtime.save_capability_settings(
        capability_id,
        payload.merge_strategy,
        payload.ttl_days,
        payload.cache_enabled,
    )


@router.get("/api/admin/capture-policies")
async def api_admin_capture_policies() -> list[dict[str, object]]:
    return admin_runtime.list_capture_policies()


@router.get("/api/admin/capture-overview")
async def api_admin_capture_overview() -> list[dict[str, object]]:
    return admin_runtime.list_capture_overview()


@router.get("/api/admin/capture-policies/{capability_id}")
async def api_admin_capture_policy(capability_id: str) -> dict[str, object]:
    return admin_runtime.get_capture_policy(capability_id)


@router.put("/api/admin/capture-policies/{capability_id}")
async def api_admin_capture_policy_update(capability_id: str, payload: CapturePolicyPayload) -> dict[str, object]:
    return admin_runtime.save_capture_policy(capability_id, payload.model_dump())


@router.get("/api/admin/capture-runs")
async def api_admin_capture_runs(
    capability_id: str = "",
    status: str = "",
    limit: int = Query(100, ge=1, le=500),
) -> list[dict[str, object]]:
    return admin_runtime.list_capture_runs(capability_id, status, limit)


@router.get("/api/admin/capture-gaps")
async def api_admin_capture_gaps(
    capability_id: str = "",
    status: str = "",
    limit: int = Query(500, ge=1, le=5000),
) -> list[dict[str, object]]:
    return admin_runtime.list_capture_gaps(capability_id, status, limit)


@router.post("/api/admin/capture-gaps/audit")
async def api_admin_audit_capture_gaps(window_count: int = Query(30, ge=1, le=250)) -> dict[str, object]:
    return await anyio.to_thread.run_sync(admin_runtime.audit_intraday_capture_gaps, window_count)


@router.post("/api/admin/capture-gaps/retry")
async def api_admin_retry_capture_gaps(window_count: int = Query(30, ge=1, le=250)) -> dict[str, object]:
    return await anyio.to_thread.run_sync(admin_runtime.retry_intraday_capture_gaps, window_count)


@router.post("/api/admin/capture-runs/{capability_id}")
async def api_admin_run_capture(capability_id: str) -> dict[str, object]:
    return await anyio.to_thread.run_sync(admin_runtime.run_capture, capability_id)


@router.post("/api/admin/capture-runs/{capability_id}/resume")
async def api_admin_resume_capture_checkpoint(
    capability_id: str,
    source_run_id: int = Query(..., ge=1),
) -> dict[str, object]:
    try:
        return await anyio.to_thread.run_sync(
            admin_runtime.resume_capture_checkpoint,
            capability_id,
            source_run_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "CAPTURE_CHECKPOINT_NOT_RESUMABLE", "message": str(exc)},
        ) from exc


@router.post("/api/admin/futures/coverage-backfill")
async def api_admin_resume_future_1m_coverage_backfill(
    max_groups: int = Query(8, ge=1, le=100),
    statement_timeout_seconds: int = Query(120, ge=1, le=1800),
) -> dict[str, object]:
    """Run a bounded coverage batch; rerun after a timeout to resume at its checkpoint."""
    return await anyio.to_thread.run_sync(
        admin_runtime.resume_future_1m_coverage_backfill,
        max_groups,
        statement_timeout_seconds,
    )


@router.post("/api/admin/data-repairs")
async def api_admin_run_data_repair(payload: DataRepairPayload) -> dict[str, object]:
    try:
        return await anyio.to_thread.run_sync(
            admin_runtime.run_data_repair,
            payload.dataset_id,
            payload.dataset_version,
            payload.scope,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "DATA_REPAIR_INVALID", "message": str(exc)}) from exc


@router.get("/api/admin/data-repairs/{repair_task_id}")
async def api_admin_get_data_repair(repair_task_id: int) -> dict[str, object]:
    try:
        return await anyio.to_thread.run_sync(admin_runtime.get_data_repair, repair_task_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "DATA_REPAIR_NOT_FOUND", "message": str(exc)}) from exc


@router.post("/api/admin/capture/run-due")
async def api_admin_run_due_captures(
    due_owner: str | None = Query(None, pattern=_DUE_OWNER_PATTERN),
) -> list[dict[str, object]]:
    if due_owner is None:
        return await anyio.to_thread.run_sync(admin_runtime.run_due_captures)
    return await anyio.to_thread.run_sync(admin_runtime.run_due_captures, due_owner)


@router.get("/api/admin/capture-runs/{run_id}/terminal")
async def api_admin_get_due_concept_quote_run(
    response: Response,
    run_id: int = Path(..., ge=1, le=2**63 - 1),
    due_owner: str = Query(..., pattern=_DUE_OWNER_PATTERN),
) -> dict[str, object]:
    run = await anyio.to_thread.run_sync(admin_runtime.get_due_concept_quote_run, run_id, due_owner)
    if run is None:
        raise HTTPException(status_code=404, detail="未确认当前待办对应的概念行情成功终态")
    response.headers["Cache-Control"] = "no-store"
    return run


@router.get("/api/admin/capture-runs/{run_id}/failed-terminal")
async def api_admin_get_due_concept_quote_failure(
    response: Response,
    run_id: int = Path(..., ge=1, le=2**63 - 1),
    due_owner: str = Query(..., pattern=_DUE_OWNER_PATTERN),
    planned_time: str | None = Query(None, min_length=19, max_length=19, pattern=r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$"),
) -> dict[str, object]:
    parsed_planned_time = None
    if planned_time is not None:
        try:
            parsed_planned_time = datetime.strptime(planned_time, "%Y-%m-%d %H:%M:%S")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="计划时点无效") from exc
    run = await anyio.to_thread.run_sync(
        admin_runtime.get_due_concept_quote_failure, run_id, due_owner, parsed_planned_time
    )
    if run is None:
        raise HTTPException(status_code=404, detail="未确认当前待办对应的完整概念行情失败终态")
    response.headers["Cache-Control"] = "no-store"
    return run


@router.get("/api/admin/due-capture-owners/{due_owner}/failed-terminal")
async def api_admin_get_due_concept_quote_failure_for_owner(
    response: Response,
    due_owner: str = Path(..., pattern=_DUE_OWNER_PATTERN),
) -> dict[str, object]:
    run = await anyio.to_thread.run_sync(admin_runtime.get_due_concept_quote_failure_for_owner, due_owner)
    if run is None:
        raise HTTPException(status_code=404, detail="未确认当前待办对应的唯一完整概念行情失败终态")
    response.headers["Cache-Control"] = "no-store"
    return run


@router.post("/api/admin/capture/run-due-async")
async def api_admin_run_due_captures_async(
    dry_run: bool = Query(False, description="仅验证异步受理入口，不创建后台 capture；用于健康检查和基准。"),
) -> dict[str, object]:
    if dry_run:
        return {"accepted": False, "dry_run": True}
    _run_detached(admin_runtime.run_due_captures, "markethub-due-captures")
    return {"accepted": True}


@router.post("/api/admin/capture/limit-order-amount/run-today")
async def api_admin_run_limit_order_amount_capture(trade_date: str = Query("")) -> dict[str, object]:
    return await anyio.to_thread.run_sync(stocks.run_limit_order_amount_capture, trade_date)


@router.get('/api/admin/warmups')
async def api_admin_warmups(limit: int = Query(50, ge=1, le=200)) -> list[dict[str, object]]:
    return admin_runtime.list_warmup_tasks(limit)


@router.get('/api/admin/warmups/{task_id}')
async def api_admin_warmup_detail(task_id: str) -> dict[str, object]:
    return admin_runtime.get_warmup_task(task_id)


@router.post('/api/admin/warmups')
async def api_admin_warmups_create(payload: WarmupTaskCreatePayload) -> dict[str, object]:
    task = admin_runtime.create_warmup_task(tuple(payload.capability_ids))
    task_id = str(task['task_id'])
    _run_detached(lambda: admin_runtime.run_warmup_task(task_id), f"markethub-warmup-{task_id[:8]}")
    return task


@router.get('/api/admin/adjustment-factor-warmups')
async def api_admin_adjustment_factor_warmups(limit: int = Query(50, ge=1, le=200)) -> list[dict[str, object]]:
    return adj_factor_warmup.list_tasks(limit)


@router.get('/api/admin/adjustment-factor-warmups/{task_id}')
async def api_admin_adjustment_factor_warmup_detail(task_id: str) -> dict[str, object]:
    return adj_factor_warmup.get_task(task_id)


@router.post('/api/admin/adjustment-factor-warmups')
async def api_admin_adjustment_factor_warmups_create(payload: AdjFactorWarmupCreatePayload) -> dict[str, object]:
    return adj_factor_warmup.create_task(payload.start_date, payload.end_date, payload.base_date)


@router.post('/api/admin/adjustment-factor-warmups/{task_id}/cancel')
async def api_admin_adjustment_factor_warmup_cancel(task_id: str) -> dict[str, object]:
    return adj_factor_warmup.cancel_task(task_id)


@router.get("/api/admin/runtime-health")
async def api_admin_runtime_health() -> dict[str, object]:
    return admin_runtime.get_runtime_health()


@router.get("/api/admin/runtime-audit")
async def api_admin_runtime_audit(
    day: str = "",
    profile_id: str = "",
    capability_id: str = "",
    contract_name: str = "",
    package_id: str = "",
    source_instance_id: str = "",
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, object]:
    return admin_runtime.get_runtime_audit(day, profile_id, capability_id or contract_name, package_id, source_instance_id, offset, limit)


@router.get("/api/admin/runtime-report")
async def api_admin_runtime_report(
    day: str = "",
    profile_id: str = "",
    capability_id: str = "",
    contract_name: str = "",
    package_id: str = "",
    source_instance_id: str = "",
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, object]:
    return admin_runtime.get_runtime_report(day, profile_id, capability_id or contract_name, package_id, source_instance_id, offset, limit)
