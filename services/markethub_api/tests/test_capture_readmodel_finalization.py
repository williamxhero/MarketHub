from __future__ import annotations

import pytest

from services import admin_runtime


class _CaptureAdmin:
    def run_capture(self, capability_id: str) -> dict[str, object]:
        return {"capability_id": capability_id, "status": "success"}

    def run_due_captures(self) -> tuple[dict[str, object], ...]:
        return (
            {"capability_id": "stocks.quotes.daily", "status": "success"},
            {"capability_id": "stocks.quotes.intraday", "status": "success"},
        )

    def run_repair(self, capability_id: str, scope: dict[str, object], dataset_version: str) -> dict[str, object]:
        return {"id": 7, "capability_id": capability_id, "status": "success"}


def _configure(monkeypatch) -> list[bool]:
    calls: list[bool] = []
    monkeypatch.setattr(admin_runtime, "_CAPTURE_ADMIN", _CaptureAdmin())
    monkeypatch.setattr(admin_runtime, "run_with_memory_log", lambda _name, _detail, operation: operation())
    monkeypatch.setattr(admin_runtime, "finalize_stock_1m_daily_coverage_state", lambda: calls.append(True))
    monkeypatch.setattr(admin_runtime, "ensure_current_stock_daily_coverage", lambda: {"complete": True})
    return calls


def test_daily_capture_materializes_daily_coverage_read_model(monkeypatch) -> None:
    _configure(monkeypatch)
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        admin_runtime,
        "ensure_current_stock_daily_coverage",
        lambda: calls.append({"complete": True}) or {"complete": True},
    )

    result = admin_runtime.run_capture("stocks.quotes.daily")

    assert result["read_model_finalization"] == {"stock_daily_coverage": {"complete": True}}
    assert calls == [{"complete": True}]


def test_daily_repair_materializes_daily_coverage_read_model(monkeypatch) -> None:
    _configure(monkeypatch)
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        admin_runtime,
        "ensure_current_stock_daily_coverage",
        lambda: calls.append({"complete": True}) or {"complete": True},
    )

    result = admin_runtime.run_data_repair("stock_daily_1d", "mhd-v1-test", {"codes": ["000001"]})

    assert result["repair_task_id"] == 7
    assert result["read_model_finalization"] == {"stock_daily_coverage": {"complete": True}}
    assert calls == [{"complete": True}]


def test_intraday_capture_finalizes_current_coverage_version(monkeypatch) -> None:
    calls = _configure(monkeypatch)

    admin_runtime.run_capture("stocks.quotes.intraday")

    assert calls == [True]


def test_due_capture_finalizes_intraday_once(monkeypatch) -> None:
    calls = _configure(monkeypatch)

    admin_runtime.run_due_captures()

    assert calls == [True]


def test_due_capture_forwards_non_default_budget(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class _BudgetCaptureAdmin:
        def run_due_captures(self, **kwargs: object) -> tuple[dict[str, object], ...]:
            calls.append(kwargs)
            return ()

    monkeypatch.setattr(admin_runtime, "_CAPTURE_ADMIN", _BudgetCaptureAdmin())
    monkeypatch.setattr(admin_runtime, "run_with_memory_log", lambda _name, _detail, operation: operation())
    monkeypatch.setattr(admin_runtime, "finalize_stock_1m_daily_coverage_state", lambda: None)
    monkeypatch.setattr(admin_runtime, "ensure_current_stock_daily_coverage", lambda: {"complete": True})

    assert admin_runtime.run_due_captures(max_duration_seconds=240) == []
    assert calls == [{"max_duration_seconds": 240}]


def test_intraday_repair_finalizes_current_coverage_version(monkeypatch) -> None:
    calls = _configure(monkeypatch)

    result = admin_runtime.run_data_repair("stock_bar_1m", "mhd-v1-test", {"codes": ["600000"]})

    assert result["repair_task_id"] == 7
    assert calls == [True]


def test_non_intraday_capture_does_not_finalize_minute_coverage(monkeypatch) -> None:
    calls = _configure(monkeypatch)

    admin_runtime.run_capture("stocks.quotes.daily")

    assert calls == []


def test_future_coverage_backfill_is_bounded_and_written_to_memory_log(monkeypatch) -> None:
    observed: dict[str, object] = {}
    monkeypatch.setattr(
        admin_runtime,
        "_resume_future_1m_coverage_backfill",
        lambda max_groups, statement_timeout_seconds: {
            "status": "success",
            "max_groups": max_groups,
            "statement_timeout_seconds": statement_timeout_seconds,
        },
    )
    monkeypatch.setattr(
        admin_runtime,
        "run_with_memory_log",
        lambda name, detail, operation: observed.update(name=name, detail=detail) or operation(),
    )

    result = admin_runtime.resume_future_1m_coverage_backfill(2, 30)

    assert result["max_groups"] == 2
    assert observed == {
        "name": "futures.coverage_backfill",
        "detail": {
            "max_groups": 2,
            "statement_timeout_seconds": 30,
            "checkpoint": "fact.future_bar_1m_coverage",
        },
    }


def test_main_continuous_capture_attempts_strict_back_adjusted_carry_forward(monkeypatch) -> None:
    _configure(monkeypatch)
    calls: list[bool] = []
    monkeypatch.setattr(admin_runtime, "carry_forward_current_back_adjusted_completeness", lambda: calls.append(True))

    admin_runtime._finalize_capture_read_models(({"capability_id": "futures.quotes.main_continuous.1m", "status": "success"},))

    assert calls == [True]


def test_main_continuous_capture_preserves_success_and_exposes_failed_closed_finalization(monkeypatch) -> None:
    _configure(monkeypatch)
    monkeypatch.setattr(admin_runtime, "carry_forward_current_back_adjusted_completeness", lambda: (_ for _ in ()).throw(RuntimeError("lineage changed")))
    result = {"capability_id": "futures.quotes.main_continuous.1m", "status": "success"}

    admin_runtime._finalize_capture_read_models((result,))

    finalization = result["read_model_finalization"]["future_1m_completeness"]
    assert result["status"] == "success"
    assert finalization["outcome"] == "failed_closed"
    assert finalization["reason"] == "completeness_finalization_error"
    assert finalization["error_type"] == "RuntimeError"
    assert finalization["next_action"]["action"] == "retry_completeness_finalization"


def test_future_1m_repair_routes_only_a_managed_registry_id(monkeypatch) -> None:
    _configure(monkeypatch)

    result = admin_runtime.run_data_repair("future_bar_1m", "mhd-v1-test", {"repair_registry_id": "ag-repair-001"})

    assert result["capability_id"] == "futures.quotes.back_adjusted_continuous.1m"
    assert result["dataset_id"] == "future_bar_1m"


@pytest.mark.parametrize("scope", ({}, {"series_type": "main_continuous"}, {"repair_registry_id": "x", "artifact_path": "/tmp/x"}, {"repair_registry_id": ""}))
def test_future_1m_repair_rejects_any_unmanaged_scope(scope: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="repair_registry_id"):
        admin_runtime.run_data_repair("future_bar_1m", "mhd-v1-test", scope)


def test_capture_admin_wires_managed_evidence_and_registry_guard(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class Job:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

    class Admin:
        def __init__(self, *, job) -> None:
            captured["job"] = job

    monkeypatch.setattr(admin_runtime, "_CAPTURE_ADMIN", None)
    monkeypatch.setattr(admin_runtime, "QuoteMuxCaptureJob", Job)
    monkeypatch.setattr(admin_runtime, "QuoteMuxCaptureAdmin", Admin)
    monkeypatch.setattr(admin_runtime, "require_current", lambda _capability, version: version)

    admin_runtime._capture_admin()

    assert captured["back_adjusted_repair_evidence"].__class__.__name__ == "ManagedBackAdjustedRepairEvidenceRegistry"
    assert captured["dataset_version_guard"].require_current("futures.quotes.back_adjusted_continuous.1m", "mhd-v1-test") is not None
