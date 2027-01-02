from __future__ import annotations

try:
    from fastapi import Depends, FastAPI, HTTPException, Request
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
    from fastapi.exceptions import RequestValidationError
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.staticfiles import StaticFiles
except ImportError as exc:
    raise RuntimeError("请先执行: pip install -r requirements.dev.txt") from exc

import logging
import os
import re
from datetime import datetime
from pathlib import Path
import stat

import anyio.to_thread

from core.config import HOST, PORT, STATIC_FAVICON_PATH, STATIC_INDEX_PATH
from data_threads import get_data_thread_pool_metrics, get_quote_thread_pool_metrics
from openapi_docs import install_openapi_schema
from quotemux.config_runtime.validation import ConfigValidationError
from quotemux.models import ApiError
from quotemux.infra.db.availability import get_fact_ref_availability
from quotemux.infra.db.client import close_pool, get_pool_metrics
from quotemux.infra.db.read_client import close_read_pool, get_read_pool_metrics
from quotemux.runtime_core.audit import read_fallback_summary
from quotemux.runtime_core.health import get_provider_metrics
from quotemux.store.capture import CapturePolicyUnavailable, reconcile_stale_capture_runs
from routers.admin import router as admin_router
from routers.concepts import router as concepts_router
from routers.concepts_runtime import router as concepts_runtime_router
from routers.data_health import router as data_health_router
from routers.docs_search import router as docs_router
from routers.etfs import router as etfs_router
from routers.exports import router as exports_router
from routers.futures import router as futures_router
from routers.indexes import router as indexes_router
from routers.markets import router as markets_router
from routers.news import router as news_router
from routers.p0_fundamentals import router as p0_fundamentals_router
from routers.rankings import router as rankings_router
from routers.stocks import api_stock_catalog, api_stock_name_history_batch, router as stocks_router
from services import adj_factor_warmup, daily_window, live_bars, reader_packages
from services.dataset_versions import VERSION_CONTRACT, current_dataset_publications, current_dataset_versions
from services.versioned_object_cache import snapshot as object_cache_metrics
from services.market_data_version import current_market_data_version
from services.stock_catalog_publication import (
    is_stock_catalog_projection,
    catalog_publication_readiness,
    catalog_unavailable,
    stock_catalog_read_version,
)
from services.performance_metrics import PerformanceMetrics, PerformanceMetricsMiddleware
from starlette.routing import Match


SYNC_ROUTE_THREAD_TOKENS = 100
# Source releases keep the console beside the API. A wheel can live at
# any depth and must not search unrelated ancestors for a console.
_API_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = (
    _API_ROOT.parent.parent.parent
    if _API_ROOT.parts[-3:] == ("services", "markethub_api", "src")
    else _API_ROOT
)
CONSOLE_ROOT = PROJECT_ROOT / "services" / "markethub_console"
CONSOLE_DIST_ROOT = CONSOLE_ROOT / "dist"
CONSOLE_WEB_ROOT = CONSOLE_ROOT / "web"


def _console_index_html() -> str:
    for root in (CONSOLE_DIST_ROOT, CONSOLE_WEB_ROOT):
        index = root / "index.html"
        if not index.is_file():
            continue
        try:
            return index.read_text(encoding="utf-8")
        except (FileNotFoundError, IsADirectoryError):
            continue
    raise HTTPException(status_code=503, detail="MarketHub 管理控制台未安装")


def _get_cors_origins() -> list[str]:
    configured = os.getenv("MARKETHUB_CORS_ORIGINS", "")
    values = ["http://127.0.0.1:8803", "http://localhost:8803"]
    if configured != "":
        values.extend(configured.split(","))
    origins: list[str] = []
    for value in values:
        origin = value.strip()
        if origin != "" and origin not in origins:
            origins.append(origin)
    return origins


app = FastAPI(
    title="整合 API 服务",
    version=os.getenv("MARKETHUB_RELEASE", "0.2.0"),
    docs_url="/api/openapi",
    redoc_url=None,
    openapi_url="/api/openapi.json",
)
_DUE_OWNER_RECOVERY_SKIP_STARTUP_WORK = os.getenv("MARKETHUB_DUE_OWNER_RECOVERY_SKIP_STARTUP_WORK") == "1"
_DUE_OWNER_RECOVERY_GATE_FILE = os.getenv("MARKETHUB_DUE_OWNER_RECOVERY_GATE_FILE", "")


def _due_owner_recovery_gate_active() -> bool:
    if not _DUE_OWNER_RECOVERY_GATE_FILE:
        return False
    try:
        Path(_DUE_OWNER_RECOVERY_GATE_FILE).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


@app.middleware("http")
async def due_owner_recovery_gate(request: Request, call_next):
    if _due_owner_recovery_gate_active():
        path = request.url.path
        allowed = (
            request.method == "GET"
            and (
                path == "/api/health"
                or re.fullmatch(r"/api/admin/due-capture-owners/due-owner\.[A-Za-z0-9]{10}/failed-terminal", path)
                or re.fullmatch(r"/api/admin/capture-runs/[1-9][0-9]*/failed-terminal", path)
            )
        )
        if not allowed:
            return JSONResponse(status_code=503, content={
                "code": "DUE_OWNER_RECOVERY_GATE",
                "message": "恢复读回期间暂不接受其他 API 请求",
            })
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=_get_cors_origins(),
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type"],
)
app.include_router(stocks_router)
app.include_router(etfs_router)
app.include_router(exports_router)
app.include_router(futures_router)
app.include_router(concepts_runtime_router)
app.include_router(concepts_router)
app.include_router(indexes_router)
app.include_router(markets_router)
app.include_router(news_router)
app.include_router(p0_fundamentals_router)
app.include_router(rankings_router)
app.include_router(docs_router)
app.include_router(admin_router)
app.include_router(data_health_router)


@app.get("/stock-identity/api/health", summary="股票身份刷新专用版本")
def stock_identity_health() -> dict[str, str]:
    """仅供单版本目录客户端使用。以 /stock-identity 为根路径读取目录和名称历史。"""
    readiness = catalog_publication_readiness()
    if not readiness.registry_active or readiness.current is None:
        raise catalog_unavailable()
    pin = stock_catalog_read_version(current_market_data_version())
    if not is_stock_catalog_projection(pin):
        raise catalog_unavailable()
    return {"status": "ok", "data_version": pin, "stock_catalog_data_version": pin}


async def _require_stock_identity_pin(data_version: str) -> None:
    if not is_stock_catalog_projection(data_version):
        raise HTTPException(status_code=409, detail={
            "code": "CATALOG_PROJECTION_VERSION_REQUIRED",
            "message": "请从 /stock-identity/api/health 重新读取版本并从第一页开始。",
        })


for _path, _handler in (
    ("catalog", api_stock_catalog),
    ("name-history", api_stock_name_history_batch),
):
    app.add_api_route(
        f"/stock-identity/api/stocks/{_path}", _handler, methods=["GET"],
        dependencies=[Depends(_require_stock_identity_pin)], tags=["股票身份刷新"],
    )


install_openapi_schema(app)


performance_metrics = PerformanceMetrics()
logger = logging.getLogger(__name__)


def _normalized_route(scope: dict[str, object]) -> str:
    for route in app.router.routes:
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return str(getattr(route, "path", "__unmatched__"))
    return "__unmatched__"


app.add_middleware(
    PerformanceMetricsMiddleware,
    metrics=performance_metrics,
    route_resolver=_normalized_route,
)

if (CONSOLE_DIST_ROOT / "assets").exists():
    app.mount("/admin/assets", StaticFiles(directory=str(CONSOLE_DIST_ROOT / "assets")), name="admin-assets")


def _format_validation_error_message(exc: RequestValidationError) -> tuple[str, str]:
    # 统一把 FastAPI 的字段校验错误压平成可直接返回给下游的文本。
    messages: list[str] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", []) if part != "body")
        message = str(error.get("msg", "参数不合法"))
        if location == "":
            messages.append(message)
            continue
        messages.append(f"{location}: {message}")
    if messages == []:
        return "请求参数校验失败", ""
    return messages[0], " | ".join(messages[1:])


def get_sync_thread_pool_metrics() -> dict[str, int]:
    limiter = anyio.to_thread.current_default_thread_limiter()
    return {
        "total_tokens": limiter.total_tokens,
        "borrowed_tokens": limiter.borrowed_tokens,
        "available_tokens": limiter.available_tokens,
    }


@app.on_event("startup")
async def on_startup() -> None:
    if _DUE_OWNER_RECOVERY_GATE_FILE:
        gate_path = Path(_DUE_OWNER_RECOVERY_GATE_FILE)
        try:
            gate_stat = gate_path.lstat()
            gate_data = gate_path.read_bytes()
        except OSError as exc:
            raise RuntimeError("恢复请求门禁文件不可用") from exc
        expected_gate = b"QR265 due-owner recovery request gate\n"
        if not stat.S_ISREG(gate_stat.st_mode) or gate_stat.st_uid != 0 or gate_data != expected_gate:
            raise RuntimeError("恢复请求门禁文件身份无效")
    # MarketHub 绝大多数接口仍是同步路由，需要给共享线程池留出余量，避免探活和文档入口被一起饿死。
    limiter = anyio.to_thread.current_default_thread_limiter()
    limiter.total_tokens = SYNC_ROUTE_THREAD_TOKENS
    if _DUE_OWNER_RECOVERY_SKIP_STARTUP_WORK:
        logger.warning("due-owner recovery cutover; startup reconciliation and background resume are disabled")
        return
    reader_packages.ensure_reader_packages_ready()
    try:
        result = await anyio.to_thread.run_sync(reconcile_stale_capture_runs)
    except Exception:
        logger.exception("stale capture run reconciliation failed during startup")
    else:
        logger.info("stale capture run reconciliation completed: %s", result)
    adj_factor_warmup.resume_tasks()


@app.on_event("shutdown")
async def on_shutdown() -> None:
    if not _due_owner_recovery_gate_active():
        adj_factor_warmup.stop_tasks()
    close_pool()
    close_read_pool()


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException) -> JSONResponse:
    if isinstance(exc.detail, dict):
        code = str(exc.detail.get("code", f"HTTP_{exc.status_code}"))
        message = str(exc.detail.get("message", "请求失败"))
        # Some repair errors carry an actionable JSON template.  Preserve that
        # object rather than stringifying it through the legacy ApiError model.
        return JSONResponse(status_code=exc.status_code, content={"code": code, "message": message, "details": exc.detail.get("details", "")})
    detail = exc.detail if isinstance(exc.detail, str) else "请求失败"
    payload = ApiError(code=f"HTTP_{exc.status_code}", message=detail)
    return JSONResponse(status_code=exc.status_code, content=payload.model_dump())


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    message, details = _format_validation_error_message(exc)
    payload = ApiError(code="HTTP_422", message=message, details=details)
    return JSONResponse(status_code=422, content=payload.model_dump())


@app.exception_handler(ConfigValidationError)
async def config_validation_exception_handler(_: Request, exc: ConfigValidationError) -> JSONResponse:
    details = " | ".join(f"{issue.field}: {issue.message}" for issue in exc.issues)
    payload = ApiError(code="VALIDATION_FAILED", message="运行时配置校验失败", details=details)
    return JSONResponse(status_code=422, content=payload.model_dump())


@app.exception_handler(ValueError)
async def value_error_exception_handler(_: Request, exc: ValueError) -> JSONResponse:
    payload = ApiError(code="VALIDATION_FAILED", message=str(exc))
    return JSONResponse(status_code=422, content=payload.model_dump())


@app.exception_handler(KeyError)
async def key_error_exception_handler(_: Request, exc: KeyError) -> JSONResponse:
    payload = ApiError(code="UNKNOWN_RESOURCE", message=str(exc).strip("'"))
    return JSONResponse(status_code=404, content=payload.model_dump())


@app.exception_handler(CapturePolicyUnavailable)
async def capture_policy_unavailable_handler(_: Request, exc: CapturePolicyUnavailable) -> JSONResponse:
    payload = ApiError(code="CAPTURE_POLICY_UNAVAILABLE", message=str(exc))
    return JSONResponse(status_code=503, content=payload.model_dump())


@app.exception_handler(Exception)
async def unexpected_exception_handler(_: Request, exc: Exception) -> JSONResponse:
    payload = ApiError(code="INTERNAL_ERROR", message="服务内部错误", details=str(exc))
    return JSONResponse(status_code=500, content=payload.model_dump())


@app.get("/")
async def home() -> FileResponse:
    return FileResponse(STATIC_INDEX_PATH)


@app.get("/favicon.ico")
async def favicon() -> FileResponse:
    return FileResponse(STATIC_FAVICON_PATH, media_type="image/svg+xml")


@app.get("/console")
async def console() -> RedirectResponse:
    return RedirectResponse("/admin")


@app.get("/admin", response_class=HTMLResponse)
@app.get("/admin/", response_class=HTMLResponse)
async def admin_console() -> HTMLResponse:
    return HTMLResponse(_console_index_html())


@app.get("/admin-console", response_class=HTMLResponse)
@app.get("/admin-console/", response_class=HTMLResponse)
async def admin_console_alias() -> HTMLResponse:
    return await admin_console()


@app.get("/api/console/config")
async def console_config() -> dict[str, str]:
    return {
        "admin_api_base_url": os.getenv("MARKETHUB_ADMIN_API_BASE_URL", ""),
    }


@app.get(
    "/api/health",
    summary="返回服务健康状态",
    description="""`GET` 返回服务健康状态。

## 返回类型

顶层返回 `HealthPayload`。

## 返回字段

- `service`（`str`）：服务标识。
- `status`（`str`）：健康状态；正常情况下为 `ok`。
- `version`（`str`）：当前服务版本。
- `updated_at`（`str`）：健康检查文案中的更新时间。
- `data_version`（`str`）：由市场事实快照指纹实时生成；市场 reader 必须携带该值，事实变更后旧值失效。
- `stock_catalog_data_version`（`str`）：目录注册表启用时返回，绑定当前沪深投影，用于股票目录和名称历史的查询与分页。
- `openapi_url`（`str`）：公开 OpenAPI JSON 的相对路径。
- `docs_url`（`str`）：公开 Swagger UI 的相对路径。""",
)
async def health() -> dict[str, object]:
    # 健康检查只做轻量存活探针，避免把索引构建耗时耦合进监控。
    catalog_readiness = catalog_publication_readiness()
    if catalog_readiness.registry_active and catalog_readiness.current is None:
        raise catalog_unavailable()
    dataset_versions = current_dataset_versions()
    market_version = current_market_data_version()
    result: dict[str, object] = {
        "service": "integration_api",
        "status": "ok",
        "version": app.version,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_version": market_version,
        "version_contract": VERSION_CONTRACT,
        "dataset_versions": dataset_versions,
        "dataset_publications": current_dataset_publications(dataset_versions),
        "live_bars": live_bars.get_current_bar_health(),
        "openapi_url": "/api/openapi.json",
        "docs_url": "/api/openapi",
    }
    if catalog_readiness.registry_active and market_version:
        result["stock_catalog_data_version"] = stock_catalog_read_version(market_version)
    return result


@app.get("/api/diagnostics/connections")
async def connection_diagnostics() -> dict[str, object]:
    return {
        "provider_runtime": get_provider_metrics(),
        "fallback_runtime": read_fallback_summary(),
        "store_db_pool": get_pool_metrics(),
        "read_db_pool": get_read_pool_metrics(),
        "data_thread_pool": get_data_thread_pool_metrics(),
        "quote_thread_pool": get_quote_thread_pool_metrics(),
        "sync_thread_pool": get_sync_thread_pool_metrics(),
        "daily_window_response_cache": daily_window.response_cache_metrics(),
        "versioned_object_cache": object_cache_metrics(),
    }


@app.get("/api/diagnostics/fact-ref")
async def fact_ref_diagnostics() -> dict[str, object]:
    return get_fact_ref_availability()


@app.get("/api/diagnostics/performance")
async def performance_diagnostics() -> dict[str, object]:
    return performance_metrics.snapshot()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=HOST, port=PORT)


