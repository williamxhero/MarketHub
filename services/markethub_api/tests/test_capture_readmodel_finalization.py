from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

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


GLOBAL_UPDATE_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "dailyupdate" / "global-data-update.sh"
OWNER = "due-owner.abcdefghij"
BASE_URL = "http://127.0.0.1:1"


def _due_capture_validator() -> str:
    script = GLOBAL_UPDATE_SCRIPT.read_text(encoding="utf8")
    return script.split("validate_capture_response() {", 1)[1].split("<<'PY'", 1)[1].split("\nPY\n", 1)[0]


def _due_capture_receipt(tmp_path: Path, payload: object, *, valid_digest: bool = True) -> tuple[Path, Path]:
    response = tmp_path / "response.json"
    raw = json.dumps(payload, separators=(",", ":")).encode("utf8")
    response.write_bytes(raw)
    digest = tmp_path / "response.sha256"
    digest_hex = hashlib.sha256(raw).hexdigest() if valid_digest else "0" * 64
    digest.write_bytes(f"{digest_hex}  -\n".encode("ascii"))
    return response, digest


def test_due_owner_recovery_classifies_digest_bound_empty_response_as_failure(monkeypatch, tmp_path, capsys) -> None:
    response, digest = _due_capture_receipt(tmp_path, [])
    monkeypatch.setattr(sys, "argv", ["-", "recover", str(response), str(digest), OWNER, BASE_URL])

    with pytest.raises(SystemExit) as result:
        exec(_due_capture_validator(), {})

    assert result.value.code == 0
    assert capsys.readouterr().out.strip() == "terminal"


def test_due_owner_recovery_rejects_response_digest_mismatch(monkeypatch, tmp_path) -> None:
    response, digest = _due_capture_receipt(tmp_path, [], valid_digest=False)
    monkeypatch.setattr(sys, "argv", ["-", "recover", str(response), str(digest), OWNER, BASE_URL])

    with pytest.raises(SystemExit, match="due response digest mismatch"):
        exec(_due_capture_validator(), {})


@pytest.mark.parametrize("corrupt_digest", [False, True])
def test_due_owner_shell_recovery_archives_empty_terminal_failure(corrupt_digest: bool) -> None:
    if sys.platform == "win32":
        if shutil.which("wsl") is None:
            pytest.skip("WSL is required for the owner-marker recovery integration on Windows")
        command = ["wsl", "--cd", "/", "bash", "-s"]
    else:
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("bash is required for the owner-marker recovery integration")
        command = [bash, "-s"]

    script = GLOBAL_UPDATE_SCRIPT.read_text(encoding="utf8")
    sections = "\n".join(
        (
            "check_owner_lock() {" + script.split("check_owner_lock() {", 1)[1].split("acquire_update_lock() {", 1)[0],
            "save_once() {" + script.split("save_once() {", 1)[1].split("validate_capture_response() {", 1)[0],
            "validate_capture_response() {"
            + script.split("validate_capture_response() {", 1)[1].split("seal_failed_due_owner() (", 1)[0],
        )
    )
    harness = f"""set -eu
RUNTIME_ROOT=$(mktemp -d)
trap 'rm -rf -- "$RUNTIME_ROOT"' EXIT
RUN_ROOT="$RUNTIME_ROOT/runs"
mkdir -p "$RUNTIME_ROOT/data-update" "$RUNTIME_ROOT/locks" "$RUN_ROOT"
MARKETHUB_PYTHON=python3
MARKETHUB_BASE_URL={BASE_URL}
MARKETHUB_GLOBAL_UPDATE_LOCK_PATH="$RUNTIME_ROOT/locks/global-data-update.lock"
MARKETHUB_DUE_CAPTURE_PENDING_PATH="$RUNTIME_ROOT/data-update/pending-due-owner"
receipt_dir=
log() {{ :; }}
""" + sections + f"""
owner={OWNER}
receipt_dir="$RUNTIME_ROOT/data-update/$owner"
mkdir "$receipt_dir"
printf '%s\\n' "$owner" > "$receipt_dir/owner"
ln "$receipt_dir/owner" "$MARKETHUB_DUE_CAPTURE_PENDING_PATH"
printf '[]' > "$receipt_dir/response.json"
sha256sum < "$receipt_dir/response.json" > "$receipt_dir/response-complete"
printf '200\\n' > "$receipt_dir/http-status"
"""
    if corrupt_digest:
        harness += "printf '0  -\\n' > \"$receipt_dir/response-complete\"\n"
        harness += "if recover_due_owner; then exit 91; fi\n"
        harness += "test -f \"$MARKETHUB_DUE_CAPTURE_PENDING_PATH\"\n"
        harness += "test ! -e \"$receipt_dir/terminal-owner\"\n"
    else:
        harness += "recover_due_owner\n"
        harness += "test ! -e \"$MARKETHUB_DUE_CAPTURE_PENDING_PATH\"\n"
        harness += "test \"$receipt_dir/owner\" -ef \"$receipt_dir/terminal-owner\"\n"
        harness += "test ! -e \"$receipt_dir/completed-owner\"\n"

    result = subprocess.run(command, input=harness.encode("utf8"), capture_output=True, timeout=25)
    assert result.returncode == 0, (result.stdout.decode("utf8", "replace"), result.stderr.decode("utf8", "replace"))
