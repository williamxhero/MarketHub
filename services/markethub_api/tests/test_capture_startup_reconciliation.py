from __future__ import annotations

import asyncio
from pathlib import Path

import main


def _disable_unrelated_startup_work(monkeypatch) -> None:
    monkeypatch.setattr(main.reader_packages, "ensure_reader_packages_ready", lambda: None)
    monkeypatch.setattr(main.adj_factor_warmup, "resume_tasks", lambda: None)


async def _run_sync_inline(function, *args, **kwargs):
    return function(*args, **kwargs)


def test_startup_reconciles_orphaned_capture_runs(monkeypatch) -> None:
    _disable_unrelated_startup_work(monkeypatch)
    calls: list[str] = []
    result = {"candidate_count": 1, "reconciled_run_ids": [6019], "active_capability_ids": []}

    def reconcile() -> dict[str, object]:
        calls.append("reconcile")
        return result

    monkeypatch.setattr(main, "reconcile_stale_capture_runs", reconcile, raising=False)
    monkeypatch.setattr(main.anyio.to_thread, "run_sync", _run_sync_inline)

    asyncio.run(main.on_startup())

    assert calls == ["reconcile"]


def test_startup_continues_when_stale_run_reconciliation_fails(monkeypatch, caplog) -> None:
    _disable_unrelated_startup_work(monkeypatch)

    def reconcile() -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(main, "reconcile_stale_capture_runs", reconcile, raising=False)
    monkeypatch.setattr(main.anyio.to_thread, "run_sync", _run_sync_inline)

    asyncio.run(main.on_startup())

    assert "stale capture run reconciliation failed" in caplog.text


def test_deploy_service_units_allow_six_hour_capture_to_drain() -> None:
    project_root = Path(__file__).resolve().parents[3]
    service_templates = (
        project_root / "migrations/storage_v2_20260823/install_release_linux.sh",
        project_root / "scripts/local/deploy_yosef_server.ps1",
    )

    for template_path in service_templates:
        template = template_path.read_text(encoding="utf-8")
        assert "TimeoutStopSec=22200s" in template
