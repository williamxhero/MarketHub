from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from urllib.request import Request, urlopen


TASK_ID = "markethub_global_data_update"
INTRADAY_TASK_ID = "markethub_stock_intraday_capture"
SUSPENSION_TASK_ID = "markethub_stock_suspension_eligibility"


def _runtime_root() -> Path:
    script = Path(__file__).resolve()
    default_root = (script.parents[1] if script.parent.name == "scripts" else
                    Path(os.getenv("MARKETHUB_CODE_ROOT") or script.parents[3]) / "runtime")
    root = Path(os.getenv("MARKETHUB_RUNTIME_ROOT") or default_root).expanduser()
    if not root.is_absolute():
        raise ValueError("MARKETHUB_RUNTIME_ROOT must be absolute")
    return root


def _load_task_environment() -> None:
    explicit = os.getenv("MARKETHUB_ENV_PATH")
    env_path = Path(explicit or _runtime_root() / "env/markethub.env").expanduser()
    if explicit or env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
        requested_root = os.getenv("MARKETHUB_RUNTIME_ROOT")
        if requested_root and any(line.startswith("MARKETHUB_RUNTIME_ROOT=") and line.split("=", 1)[1] != requested_root
                                  for line in lines):
            raise ValueError(f"Conflicting MARKETHUB_RUNTIME_ROOT in {env_path}")
        for raw in lines:
            key, _, value = raw.partition("=")
            if key in {"MARKETHUB_RUNTIME_ROOT", "MARKETHUB_TASK_CENTER_URL"} and value:
                os.environ.setdefault(key, value)


def desired_task() -> dict[str, object]:
    runtime = _runtime_root()
    return {
        "task_id": TASK_ID,
        "name": "MarketHub stock daily close readiness 1605",
        "group_name": "MARKETHUB",
        "enabled": True,
        "schedule_type": "cron",
        "schedule_value": "5 16 * * *",
        "startup_delay_minutes": 0,
        "timezone": "Asia/Shanghai",
        "executor_type": "shell_file",
        "script_path": str(runtime / "scripts/global-data-update-with-health.sh"),
        "working_directory": str(runtime),
        "argument_text": "",
        "timeout_seconds": 21600,
        "description": (
            "交易日 16:05 启动 source-native 日线快照；等待源数据稳定后，只有目标日完整覆盖和健康门槛通过，"
            "才允许后续 AI 正式时点使用或发布。"
        ),
    }


def desired_intraday_task() -> dict[str, object]:
    runtime = _runtime_root()
    return {
        "task_id": INTRADAY_TASK_ID,
        "name": "MarketHub stock 1m intraday capture",
        "group_name": "MARKETHUB",
        "enabled": True,
        "schedule_type": "cron",
        "schedule_value": "15 20 * * 1-5",
        "startup_delay_minutes": 0,
        "timezone": "Asia/Shanghai",
        "executor_type": "shell_file",
        "script_path": str(runtime / "scripts/stock-intraday-capture-with-health.sh"),
        "working_directory": str(runtime),
        "argument_text": "",
        "timeout_seconds": 21600,
        "description": (
            "每个交易日北京时间 20:15 串行触发 QuoteMux stocks.quotes.intraday；"
            "要求 1m 缺口采集完整成功，未完成则保留缺口并让任务失败。"
        ),
    }


def desired_suspension_task() -> dict[str, object]:
    runtime = _runtime_root()
    return {
        "task_id": SUSPENSION_TASK_ID,
        "name": "MarketHub stock full-day suspension eligibility",
        "group_name": "MARKETHUB",
        "enabled": True,
        "schedule_type": "cron",
        "schedule_value": "45 19 * * 1-5",
        "startup_delay_minutes": 0,
        "timezone": "Asia/Shanghai",
        "executor_type": "shell_file",
        "script_path": str(runtime / "scripts/stock-suspension-eligibility-reconcile.sh"),
        "working_directory": str(runtime),
        "argument_text": "",
        "timeout_seconds": 1800,
        "description": "核对当日零成交日线与 AKShare 东方财富整日停牌原始记录；保留来源审计并刷新分钟缺口资格。",
    }


def reconcile(base_url: str) -> dict[str, object]:
    return _reconcile_task(base_url, desired_task())


def reconcile_intraday(base_url: str) -> dict[str, object]:
    return _reconcile_task(base_url, desired_intraday_task())


def reconcile_suspension(base_url: str) -> dict[str, object]:
    return _reconcile_task(base_url, desired_suspension_task())


def _reconcile_task(base_url: str, expected: dict[str, object]) -> dict[str, object]:
    with urlopen(f"{base_url.rstrip('/')}/api/tasks", timeout=30) as response:
        existing = json.load(response)
    if not isinstance(existing, list):
        raise RuntimeError("Task Center returned a non-list task index")
    task_exists = any(isinstance(item, dict) and item.get("task_id") == expected["task_id"]
                      for item in existing)
    payload = json.dumps(expected, ensure_ascii=False).encode("utf-8")
    request = Request(
        (f"{base_url.rstrip('/')}/api/tasks/{expected['task_id']}" if task_exists
         else f"{base_url.rstrip('/')}/api/tasks"),
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="PUT" if task_exists else "POST",
    )
    with urlopen(request, timeout=30) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise RuntimeError("Task Center returned a non-object response")
    for field in ("task_id", "schedule_type", "schedule_value", "timezone", "script_path"):
        if result.get(field) != expected[field]:
            raise RuntimeError(f"Task Center reconciliation mismatch: {field}")
    return result


def main() -> int:
    _load_task_environment()
    parser = argparse.ArgumentParser(description="Reconcile MarketHub Task Center schedules")
    parser.add_argument("--base-url", default=os.getenv("MARKETHUB_TASK_CENTER_URL", ""))
    parser.add_argument("--task", choices=("readiness", "intraday", "suspension"), default="readiness")
    parser.add_argument("--print", action="store_true", dest="print_only")
    args = parser.parse_args()
    if not args.print_only and not args.base_url.strip():
        if _runtime_root() != Path("/data/markethub"):
            raise RuntimeError("Set MARKETHUB_TASK_CENTER_URL in markethub.env or pass --base-url for this runtime")
        args.base_url = "http://127.0.0.1:8810"
    if args.task == "intraday":
        result = desired_intraday_task() if args.print_only else reconcile_intraday(args.base_url)
    elif args.task == "suspension":
        result = desired_suspension_task() if args.print_only else reconcile_suspension(args.base_url)
    else:
        result = desired_task() if args.print_only else reconcile(args.base_url)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
