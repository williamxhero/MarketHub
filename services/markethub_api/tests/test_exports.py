from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pandas as pd
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers.exports import router
from services import exports
from services.dataset_versions import STOCK_DAILY_SCOPE, STOCK_DAILY_SOURCE_IDENTITY_VERSION


def _app(tmp_path: Path, monkeypatch) -> tuple[TestClient, str, bytes]:
    version = "mhd-v1-" + "a" * 64
    root = tmp_path / "stock_daily_1d" / version
    file_path = root / "year=2021" / "month=01" / "bars.parquet"
    file_path.parent.mkdir(parents=True)
    content = b"0123456789"
    file_path.write_bytes(content)
    manifest = {
        "dataset_id": "stock_daily_1d", "dataset_version": version,
        "market_data_version": "mhf-v1-" + "b" * 64,
        "schema_version": exports.DAILY_MANIFEST_SCHEMA,
        "market_scope": STOCK_DAILY_SCOPE,
        "range": {"start": "2021-01-01", "end": "2021-01-31"},
        "partitions": [{
            "start": "2021-01-01", "end_exclusive": "2021-02-01",
            "market_scope": STOCK_DAILY_SCOPE,
            "source_identity_version": STOCK_DAILY_SOURCE_IDENTITY_VERSION,
        }],
        "files": [{"path": "year=2021/month=01/bars.parquet", "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}],
    }
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("MARKETHUB_EXPORT_ROOT", str(tmp_path))
    mapping = pd.DataFrame([{
        "dataset_version": version,
        "manifest_sha256": hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest(),
        "relative_root": f"stock_daily_1d/{version}",
    }])
    monkeypatch.setattr(exports, "query_dataframe", lambda sql, params: mapping if params == (exports.DATASET_ID, manifest["market_data_version"]) else pd.DataFrame())
    app = FastAPI()
    app.include_router(router)
    return TestClient(app), version, content


def test_manifest_and_single_range(monkeypatch, tmp_path: Path) -> None:
    client, version, content = _app(tmp_path, monkeypatch)
    manifest = client.get(f"/api/exports/stock_daily_1d/{version}/manifest")
    assert manifest.status_code == 200
    assert manifest.headers["cache-control"] == "public,max-age=31536000,immutable"
    assert client.get(
        f"/api/exports/stock_daily_1d/{version}/manifest",
        headers={"If-None-Match": manifest.headers["etag"]},
    ).status_code == 304
    response = client.get(
        f"/api/exports/stock_daily_1d/{version}/files/year=2021/month=01/bars.parquet",
        headers={"Range": "bytes=2-5"},
    )
    assert response.status_code == 206
    assert response.content == content[2:6]
    assert response.headers["content-range"] == "bytes 2-5/10"
    assert response.headers["accept-ranges"] == "bytes"
    suffix = client.get(
        f"/api/exports/stock_daily_1d/{version}/files/year=2021/month=01/bars.parquet",
        headers={"Range": "bytes=-4"},
    )
    assert suffix.status_code == 206
    assert suffix.content == content[-4:]
    assert suffix.headers["content-range"] == "bytes 6-9/10"
    full = client.get(f"/api/exports/stock_daily_1d/{version}/files/year=2021/month=01/bars.parquet")
    assert full.headers["etag"] == f'"{hashlib.sha256(content).hexdigest()}"'
    assert client.get(
        f"/api/exports/stock_daily_1d/{version}/files/year=2021/month=01/bars.parquet",
        headers={"If-None-Match": full.headers["etag"]},
    ).status_code == 304


def test_manifest_allowlist_rejects_traversal(monkeypatch, tmp_path: Path) -> None:
    client, version, _ = _app(tmp_path, monkeypatch)
    response = client.get(f"/api/exports/stock_daily_1d/{version}/files/../manifest.json")
    assert response.status_code == 404


def test_resolve_current_market_version_reuses_published_dataset(monkeypatch, tmp_path: Path) -> None:
    client, dataset_version, _ = _app(tmp_path, monkeypatch)
    market_version = "mhf-v1-" + "b" * 64
    monkeypatch.setattr(exports, "current_market_data_version", lambda: market_version)
    monkeypatch.setattr(exports, "_current_dataset_version", lambda: dataset_version)

    response = client.get(f"/api/exports/stock_daily_1d/resolve/{market_version}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["market_data_version"] == market_version
    assert payload["dataset_version"] == dataset_version
    manifest_path = tmp_path / "stock_daily_1d" / dataset_version / "manifest.json"
    assert payload["manifest_sha256"] == hashlib.sha256(manifest_path.read_bytes()).hexdigest()


def test_resolve_unpublished_stale_market_version_remains_not_found(monkeypatch, tmp_path: Path) -> None:
    client, dataset_version, _ = _app(tmp_path, monkeypatch)
    requested_version = "mhf-v1-" + "b" * 64
    current_version = "mhf-v1-" + "c" * 64
    monkeypatch.setattr(exports, "query_dataframe", lambda *_args, **_kwargs: pd.DataFrame())
    monkeypatch.setattr(exports, "current_market_data_version", lambda: current_version)
    monkeypatch.setattr(exports, "_current_dataset_version", lambda: dataset_version)

    response = client.get(f"/api/exports/stock_daily_1d/resolve/{requested_version}")

    assert response.status_code == 404


def test_resolve_current_market_version_requires_publication_mapping(monkeypatch, tmp_path: Path) -> None:
    client, dataset_version, _ = _app(tmp_path, monkeypatch)
    market_version = "mhf-v1-" + "b" * 64
    monkeypatch.setattr(exports, "query_dataframe", lambda *_args, **_kwargs: pd.DataFrame())
    monkeypatch.setattr(exports, "current_market_data_version", lambda: market_version)
    monkeypatch.setattr(exports, "_current_dataset_version", lambda: dataset_version)

    response = client.get(f"/api/exports/stock_daily_1d/resolve/{market_version}")

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "EXPORT_NOT_FOUND"


def test_resolve_current_market_version_rejects_stale_dataset(monkeypatch, tmp_path: Path) -> None:
    client, _, _ = _app(tmp_path, monkeypatch)
    market_version = "mhf-v1-" + "b" * 64
    monkeypatch.setattr(exports, "current_market_data_version", lambda: market_version)
    monkeypatch.setattr(exports, "_current_dataset_version", lambda: "mhd-v1-" + "c" * 64)

    response = client.get(f"/api/exports/stock_daily_1d/resolve/{market_version}")

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "EXPORT_SCOPE_STALE"


def test_resolve_current_market_version_rejects_manifest_market_version_drift(monkeypatch, tmp_path: Path) -> None:
    client, dataset_version, _ = _app(tmp_path, monkeypatch)
    requested_version = "mhf-v1-" + "b" * 64
    manifest_path = tmp_path / "stock_daily_1d" / dataset_version / "manifest.json"
    manifest_path.write_text(
        json.dumps({"dataset_id": "stock_daily_1d", "dataset_version": dataset_version, "market_data_version": "mhf-v1-" + "c" * 64}),
        encoding="utf-8",
    )
    monkeypatch.setattr(exports, "current_market_data_version", lambda: requested_version)
    monkeypatch.setattr(exports, "_current_dataset_version", lambda: dataset_version)

    response = client.get(f"/api/exports/stock_daily_1d/resolve/{requested_version}")

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "EXPORT_MANIFEST_INVALID"


def test_resolve_published_mapping_rejects_manifest_market_version_drift(monkeypatch, tmp_path: Path) -> None:
    client, dataset_version, _ = _app(tmp_path, monkeypatch)
    requested_version = "mhf-v1-" + "b" * 64
    manifest_path = tmp_path / "stock_daily_1d" / dataset_version / "manifest.json"
    manifest_path.write_text(
        json.dumps({"dataset_id": "stock_daily_1d", "dataset_version": dataset_version, "market_data_version": "mhf-v1-" + "c" * 64}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        exports,
        "query_dataframe",
        lambda *_args, **_kwargs: pd.DataFrame(
            [{"dataset_version": dataset_version, "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest()}]
        ),
    )

    response = client.get(f"/api/exports/stock_daily_1d/resolve/{requested_version}")

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "EXPORT_MANIFEST_INVALID"
