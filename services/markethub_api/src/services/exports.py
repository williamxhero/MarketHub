from __future__ import annotations

from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import BinaryIO, Iterator

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from quotemux.infra.db.client import query_dataframe
from services.dataset_versions import (
    DATED_RECOVERY_FORMAL_PINS,
    DATED_RECOVERY_QUOTE_PINS,
    STOCK_DAILY_SCOPE,
    dataset_version_from_state,
    has_current_stock_daily_scope,
)
from services.market_data_version import current_market_data_version
from starlette.background import BackgroundTask


DATASET_ID = "stock_daily_1d"
DAILY_MANIFEST_SCHEMA = "markethub-stock-daily-parquet-v1"
DATASET_VERSION_RE = re.compile(r"^mhd-v1-[0-9a-f]{64}$")
MARKET_VERSION_RE = re.compile(r"^mhf-v1-[0-9a-f]{64}$")
DATED_RECOVERY_DAY = date(2026, 11, 19)
SHA256_RE = re.compile(r"[0-9a-f]{64}")


def export_root() -> Path:
    return Path(os.getenv("MARKETHUB_EXPORT_ROOT", "/data/MarketHub2/exports")).expanduser().resolve()


def _dataset_root(dataset_version: str) -> Path:
    if DATASET_VERSION_RE.fullmatch(dataset_version) is None:
        raise HTTPException(status_code=404, detail={"code": "EXPORT_NOT_FOUND", "message": "数据集版本不存在"})
    root = export_root() / DATASET_ID / dataset_version
    resolved = root.resolve()
    expected_parent = (export_root() / DATASET_ID).resolve()
    if resolved.parent != expected_parent or not resolved.is_dir():
        raise HTTPException(status_code=404, detail={"code": "EXPORT_NOT_FOUND", "message": "数据集版本不存在"})
    return resolved


def _manifest_bytes(path: Path) -> tuple[dict[str, object], bytes]:
    try:
        content = path.read_bytes()
        manifest = json.loads(content.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "发布清单不可读"}) from exc
    if not isinstance(manifest, dict):
        raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "发布清单不可读"})
    return manifest, content


def _load_manifest(
    dataset_version: str, expected_market_data_version: str | None = None,
) -> tuple[Path, dict[str, object], bytes]:
    root = _dataset_root(dataset_version)
    path = root / "manifest.json"
    manifest, content = _manifest_bytes(path)
    if (
        expected_market_data_version is not None
        and MARKET_VERSION_RE.fullmatch(expected_market_data_version)
        and manifest.get("market_data_version") != expected_market_data_version
    ):
        alternate = root / "manifests" / f"{expected_market_data_version}.json"
        if alternate.is_file():
            path = alternate
            manifest, content = _manifest_bytes(path)
    if manifest.get("dataset_version") != dataset_version or manifest.get("dataset_id") != DATASET_ID:
        raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "发布清单版本不匹配"})
    if expected_market_data_version is not None and manifest.get("market_data_version") != expected_market_data_version:
        raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "发布清单市场版本不匹配"})
    return path, manifest, content


def _manifest_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def _partitions_match_range(partitions: object, first: date, last: date) -> bool:
    if not isinstance(partitions, list) or not partitions:
        return False
    expected_start = first
    for partition in partitions:
        if not isinstance(partition, dict) or _manifest_date(partition.get("start")) != expected_start:
            return False
        end_exclusive = _manifest_date(partition.get("end_exclusive"))
        if end_exclusive is None or end_exclusive <= expected_start:
            return False
        expected_start = end_exclusive
    return expected_start.toordinal() == last.toordinal() + 1


def _includes_dated_recovery(manifest: dict[str, object]) -> bool:
    bounds = manifest.get("range")
    first = _manifest_date(bounds.get("start")) if isinstance(bounds, dict) else None
    last = _manifest_date(bounds.get("end")) if isinstance(bounds, dict) else None
    has_review = "dated_recovery_review" in manifest
    if first is None or last is None or first > last:
        if has_review or "schema_version" in manifest or manifest.get("market_scope") == STOCK_DAILY_SCOPE:
            raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "发布清单日期范围无效"})
        return False
    if manifest.get("schema_version") == DAILY_MANIFEST_SCHEMA and not _partitions_match_range(
        manifest.get("partitions"), first, last,
    ):
        raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "日线分区与发布清单日期范围不一致"})
    covers_recovery = first <= DATED_RECOVERY_DAY <= last
    if has_review and not covers_recovery:
        raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "定日审核超出发布清单日期范围"})
    return covers_recovery


def _has_dated_recovery_review(manifest: dict[str, object], pins: tuple[str, ...]) -> bool:
    review = manifest.get("dated_recovery_review")
    return (
        isinstance(review, dict) and set(review) == {*pins, "trade_date"}
        and review["trade_date"] == DATED_RECOVERY_DAY.isoformat()
        and all(isinstance(review[key], str) and SHA256_RE.fullmatch(review[key]) for key in pins)
    )


def _published_mapping(market_data_version: str) -> dict[str, object] | None:
    frame = query_dataframe(
        "select dataset_version,manifest_sha256,relative_root from audit.dataset_version_publication where dataset_id=%s and market_data_version=%s",
        (DATASET_ID, market_data_version),
    )
    return frame.iloc[0].to_dict() if len(frame.index) == 1 else None


def _check_manifest_mapping(
    dataset_version: str, path: Path, market_version: str, digest: str, mapping: dict[str, object],
) -> None:
    relative_root = f"{DATASET_ID}/{dataset_version}"
    root = (export_root() / DATASET_ID).resolve() / dataset_version
    if (
        mapping.get("dataset_version") != dataset_version or mapping.get("relative_root") != relative_root
        or mapping.get("manifest_sha256") != digest
        or path not in (root / "manifest.json", root / "manifests" / f"{market_version}.json")
        or path.resolve() != path
    ):
        raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "发布清单与数据库映射不匹配"})


def _check_dated_recovery_mapping(
    dataset_version: str, path: Path, manifest: dict[str, object], digest: str,
    mapping: dict[str, object] | None = None, *, is_current: bool | None = None,
) -> None:
    market_version = manifest.get("market_data_version")
    formal_review = _has_dated_recovery_review(manifest, DATED_RECOVERY_FORMAL_PINS)
    legacy_review = not formal_review and _has_dated_recovery_review(manifest, DATED_RECOVERY_QUOTE_PINS)
    if not isinstance(market_version, str) or MARKET_VERSION_RE.fullmatch(market_version) is None or (
        "dated_recovery_review" in manifest and not (formal_review or legacy_review)
    ):
        raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "定日发布清单无效"})
    if mapping is None:
        mapping = _published_mapping(market_version)
    if mapping is None:
        raise HTTPException(status_code=404, detail={"code": "EXPORT_NOT_FOUND", "message": "市场版本没有发布映射"})
    _check_manifest_mapping(dataset_version, path, market_version, digest, mapping)
    if not formal_review:
        if is_current is None:
            is_current = current_market_data_version() == market_version
        if is_current:
            raise HTTPException(status_code=503, detail={"code": "EXPORT_SCOPE_STALE", "message": "沪深日线尚未发布"})


def _check_requested_manifest_mapping(
    dataset_version: str, path: Path, manifest: dict[str, object], content: bytes, dated_recovery: bool,
) -> None:
    if dated_recovery:
        _check_dated_recovery_mapping(dataset_version, path, manifest, hashlib.sha256(content).hexdigest())
    elif manifest.get("schema_version") == DAILY_MANIFEST_SCHEMA:
        market_version = manifest.get("market_data_version")
        if not isinstance(market_version, str) or MARKET_VERSION_RE.fullmatch(market_version) is None:
            raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "发布清单市场版本无效"})
        mapping = _published_mapping(market_version)
        if mapping is not None:
            _check_manifest_mapping(dataset_version, path, market_version, hashlib.sha256(content).hexdigest(), mapping)


def _request_manifest(
    dataset_version: str, expected_market_data_version: str | None = None,
) -> tuple[dict[str, object], bytes]:
    path, manifest, content = _load_manifest(dataset_version, expected_market_data_version)
    _check_requested_manifest_mapping(dataset_version, path, manifest, content, _includes_dated_recovery(manifest))
    return manifest, content


def _current_dataset_version() -> str:
    frame = query_dataframe(
        "select baseline_id,generation from audit.dataset_version_state where dataset_id=%s",
        (DATASET_ID,),
    )
    if len(frame.index) != 1:
        return ""
    baseline_id = str(frame.iloc[0].get("baseline_id", "") or "")
    generation = int(frame.iloc[0].get("generation", 0) or 0)
    return dataset_version_from_state(DATASET_ID, baseline_id, generation)


def _current_published_mapping(market_data_version: str) -> dict[str, str] | None:
    if current_market_data_version() != market_data_version:
        return None
    dataset_version = _current_dataset_version()
    if dataset_version == "":
        return None
    try:
        _, manifest, content = _load_manifest(dataset_version, market_data_version)
        legacy_unscoped_manifest = "market_scope" not in manifest and "schema_version" not in manifest
        if _includes_dated_recovery(manifest) or (not legacy_unscoped_manifest and not has_current_stock_daily_scope(manifest)):
            return None
        manifest_sha256 = hashlib.sha256(content).hexdigest()
    except HTTPException:
        return None
    if current_market_data_version() != market_data_version or _current_dataset_version() != dataset_version:
        return None
    return {
        "dataset_id": DATASET_ID,
        "market_data_version": market_data_version,
        "dataset_version": dataset_version,
        "manifest_sha256": manifest_sha256,
        "manifest_url": (
            f"/api/exports/{DATASET_ID}/{dataset_version}/manifest"
            f"?market_data_version={market_data_version}"
        ),
    }


def resolve_market_version(market_data_version: str) -> dict[str, str]:
    if MARKET_VERSION_RE.fullmatch(market_data_version) is None:
        raise HTTPException(status_code=404, detail={"code": "EXPORT_NOT_FOUND", "message": "市场版本没有发布映射"})
    row = _published_mapping(market_data_version)
    if row is None:
        current_mapping = _current_published_mapping(market_data_version)
        if current_mapping is not None:
            return current_mapping
        raise HTTPException(status_code=404, detail={"code": "EXPORT_NOT_FOUND", "message": "市场版本没有发布映射"})
    dataset_version = str(row["dataset_version"])
    manifest_path, manifest, content = _load_manifest(dataset_version, market_data_version)
    dated_recovery = _includes_dated_recovery(manifest)
    # Historical manifests remain accessible by immutable dataset id. Never promote
    # a pre-scope mapping to the current daily export on an unchanged market token.
    is_current = current_market_data_version() == market_data_version
    if is_current and (
        not has_current_stock_daily_scope(manifest) or dataset_version != _current_dataset_version()
    ):
        raise HTTPException(status_code=503, detail={"code": "EXPORT_SCOPE_STALE", "message": "沪深日线尚未发布"})
    actual_manifest_sha256 = hashlib.sha256(content).hexdigest()
    if dated_recovery:
        _check_dated_recovery_mapping(dataset_version, manifest_path, manifest, actual_manifest_sha256, row, is_current=is_current)
    elif manifest.get("schema_version") == DAILY_MANIFEST_SCHEMA:
        _check_manifest_mapping(dataset_version, manifest_path, market_data_version, actual_manifest_sha256, row)
    elif actual_manifest_sha256 != str(row["manifest_sha256"]):
        raise HTTPException(
            status_code=503,
            detail={"code": "EXPORT_MANIFEST_INVALID", "message": "发布清单校验和不匹配"},
        )
    return {
        "dataset_id": DATASET_ID,
        "market_data_version": market_data_version,
        "dataset_version": dataset_version,
        "manifest_sha256": str(row["manifest_sha256"]),
        "manifest_url": (
            f"/api/exports/{DATASET_ID}/{dataset_version}/manifest"
            f"?market_data_version={market_data_version}"
        ),
    }


def read_manifest(dataset_version: str, expected_market_data_version: str | None = None) -> dict[str, object]:
    return _request_manifest(dataset_version, expected_market_data_version)[0]


def manifest_response(
    dataset_version: str,
    request: Request,
    market_data_version: str | None = None,
) -> Response:
    _, content = _request_manifest(dataset_version, market_data_version)
    etag = f'"{hashlib.sha256(content).hexdigest()}"'
    headers = {
        "ETag": etag,
        "Cache-Control": "public,max-age=31536000,immutable",
        "Vary": "Accept, Accept-Encoding",
    }
    if request.headers.get("if-none-match", "") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=content, media_type="application/json", headers=headers)


def _allowed_file(dataset_version: str, relative_path: str, manifest: dict[str, object]) -> Path:
    allowed = {str(item.get("path", "")) for item in manifest.get("files", []) if isinstance(item, dict)}
    if relative_path not in allowed:
        raise HTTPException(status_code=404, detail={"code": "EXPORT_FILE_NOT_FOUND", "message": "导出文件不存在"})
    root = _dataset_root(dataset_version)
    resolved = (root / relative_path).resolve()
    if resolved == root or root not in resolved.parents or not resolved.is_file():
        raise HTTPException(status_code=404, detail={"code": "EXPORT_FILE_NOT_FOUND", "message": "导出文件不存在"})
    return resolved


def _file_chunks(handle: BinaryIO, start: int, length: int) -> Iterator[bytes]:
    remaining = length
    with handle:
        handle.seek(start)
        while remaining > 0:
            data = handle.read(min(1024 * 1024, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


def _chunks(path: Path, start: int, length: int) -> Iterator[bytes]:
    yield from _file_chunks(path.open("rb"), start, length)


def _open_verified_file(path: Path, size: object, digest: str) -> tuple[BinaryIO, int]:
    handle = None
    try:
        if type(size) is not int or size < 0:
            raise ValueError("invalid file size in manifest")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        handle = os.fdopen(os.open(path, flags), "rb")
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size != size:
            raise ValueError("file size differs from the manifest")
        actual_digest = hashlib.file_digest(handle, "sha256").hexdigest()
        after = os.fstat(handle.fileno())
        if actual_digest != digest or (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
            size, before.st_mtime_ns, before.st_ctime_ns,
        ):
            raise ValueError("file digest differs from the manifest")
    except (OSError, ValueError) as exc:
        if handle is not None:
            handle.close()
        raise HTTPException(status_code=503, detail={"code": "EXPORT_FILE_INVALID", "message": "导出文件与发布清单不匹配"}) from exc
    return handle, size


def file_response(dataset_version: str, relative_path: str, request: Request) -> Response:
    manifest_path, manifest, content = _load_manifest(dataset_version)
    dated_recovery = _includes_dated_recovery(manifest)
    if dated_recovery:
        market_data_version = request.query_params.get("market_data_version")
        if market_data_version is not None and market_data_version != manifest.get("market_data_version"):
            manifest_path, manifest, content = _load_manifest(dataset_version, market_data_version)
            if not _includes_dated_recovery(manifest):
                raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "发布清单日期范围不匹配"})
    _check_requested_manifest_mapping(dataset_version, manifest_path, manifest, content, dated_recovery)
    path = _allowed_file(dataset_version, relative_path, manifest)
    file_row = next((item for item in manifest.get("files", []) if isinstance(item, dict) and str(item.get("path", "")) == relative_path), {})
    content_sha256 = str(file_row.get("sha256", ""))
    if SHA256_RE.fullmatch(content_sha256) is None:
        raise HTTPException(status_code=503, detail={"code": "EXPORT_MANIFEST_INVALID", "message": "文件校验和缺失"})
    if dated_recovery:
        handle, size = _open_verified_file(path, file_row.get("bytes"), content_sha256)
    else:
        handle, size = None, None
    etag = f'"{content_sha256}"'
    immutable_headers = {"ETag": etag, "Cache-Control": "public,max-age=31536000,immutable", "Vary": "Accept, Accept-Encoding"}
    try:
        if request.headers.get("if-none-match", "") == etag and not request.headers.get("range", ""):
            return Response(status_code=304, headers=immutable_headers)
        if size is None:
            size = path.stat().st_size
        start, end, status = 0, size - 1, 200
        range_header = request.headers.get("range", "")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if match is None or (match.group(1) == "" and match.group(2) == ""):
                raise HTTPException(status_code=416, detail={"code": "EXPORT_RANGE_INVALID", "message": "仅支持单一 bytes Range"})
            if match.group(1) == "":
                suffix = int(match.group(2))
                if suffix <= 0 or size == 0:
                    raise HTTPException(status_code=416, detail={"code": "EXPORT_RANGE_INVALID", "message": "Range 超出文件范围"})
                start = max(0, size - suffix)
                end = size - 1
            else:
                start = int(match.group(1))
                if match.group(2) != "":
                    end = int(match.group(2))
            if start >= size or start > end:
                raise HTTPException(status_code=416, detail={"code": "EXPORT_RANGE_INVALID", "message": "Range 超出文件范围"})
            end = min(end, size - 1)
            status = 206
        length = max(0, end - start + 1)
        headers = {"Accept-Ranges": "bytes", "Content-Length": str(length), **immutable_headers}
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        chunks = _chunks(path, start, length) if handle is None else _file_chunks(handle, start, length)
        response = StreamingResponse(
            chunks, status_code=status, media_type="application/vnd.apache.parquet", headers=headers,
            background=BackgroundTask(handle.close) if handle is not None else None,
        )
        handle = None  # The response now owns the verified descriptor.
        return response
    finally:
        if handle is not None:
            handle.close()
