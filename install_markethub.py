from __future__ import annotations

import argparse
from pathlib import Path
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile


SCRIPT_ROOT = Path(__file__).resolve().parent
MARKETHUB_ROOT = SCRIPT_ROOT if (SCRIPT_ROOT / "requirements.txt").is_file() else SCRIPT_ROOT / "MarketHub"
WORKSPACE_ROOT = MARKETHUB_ROOT.parent
VENV_ROOT = WORKSPACE_ROOT / ".venv"
QUOTEMUX_ROOT = WORKSPACE_ROOT / "QuoteMux"
RUNTIME_ROOT = Path(os.getenv("MARKETHUB_RUNTIME_ROOT", str(WORKSPACE_ROOT / "runtime"))).expanduser().absolute()


def main() -> None:
    _assert_layout()
    _preflight_scripts(_script_plan(backfill_only=False))
    _preflight_environment()
    python_executable = _ensure_venv()
    _install_core_projects(python_executable)
    _check_dependencies(python_executable)
    _prepare_workspace()
    _ensure_workspace_directories()
    _install_all_packages(python_executable)
    _check_dependencies(python_executable)
    _verify_install(python_executable)
    _ensure_database_service(python_executable)
    _bootstrap_database(python_executable)
    _print_next_steps(python_executable)


def _assert_layout() -> None:
    if not QUOTEMUX_ROOT.is_dir():
        raise RuntimeError(f"缺少 QuoteMux 目录: {QUOTEMUX_ROOT}")
    if not MARKETHUB_ROOT.is_dir():
        raise RuntimeError(f"缺少 MarketHub 目录: {MARKETHUB_ROOT}")


def _ensure_venv() -> Path:
    python_executable = _venv_python_executable()
    if os.path.lexists(VENV_ROOT):
        if not (VENV_ROOT / "pyvenv.cfg").is_file() or not python_executable.is_file():
            raise RuntimeError(f"虚拟环境不完整，请先备份并移走 {VENV_ROOT}，再重新安装。")
        # A previously valid mootdx/httpx pair becomes inconsistent when
        # the API pins are applied. Detect it before the first pip write.
        subprocess.run(
            [str(python_executable), "-IB", "-c",
             "from importlib.util import find_spec; from importlib.metadata import distributions; import sys; "
             "sys.exit('旧 API 环境含 mootdx，请备份并移走 .venv 后重新安装。' "
             "if find_spec('mootdx') is not None or any(distributions(name='mootdx')) else 0)"],
            check=True,
        )
        _check_dependencies(python_executable)
        return python_executable
    subprocess.run([sys.executable, "-m", "venv", str(VENV_ROOT)], check=True)
    return _venv_python_executable()


def _venv_python_executable() -> Path:
    if sys.platform.startswith("win"):
        return VENV_ROOT / "Scripts" / "python.exe"
    return VENV_ROOT / "bin" / "python"


def _check_dependencies(python_executable: Path) -> None:
    subprocess.run([str(python_executable), "-IB", "-m", "pip", "check"],
                   env=_install_env(python_executable), check=True)


def _install_env(python_executable: Path) -> dict[str, str]:
    root = str(python_executable.parent.parent)
    env = dict(os.environ, MARKETHUB_PYTHON=str(python_executable), MARKETHUB_VENV_ROOT=root, VIRTUAL_ENV=root)
    for key in ("PYTHONHOME", "PYTHONUSERBASE", "PYTHONPATH", "PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_USER", "PIP_PYTHON"):
        env.pop(key, None)
    return env


def _install_core_projects(python_executable: Path) -> None:
    pip = [str(python_executable), "-I", "-m", "pip", "install"]
    env = _install_env(python_executable)
    subprocess.run([*pip, "--upgrade", "pip"], env=env, check=True)
    subprocess.run([*pip, "-e", str(QUOTEMUX_ROOT)], env=env, check=True)
    subprocess.run([*pip, "-r", str(MARKETHUB_ROOT / "requirements.txt")], env=env, check=True)


def _prepare_workspace() -> None:
    console_root = MARKETHUB_ROOT / 'services' / 'markethub_console'
    source_path = console_root / 'web' / 'index.html'
    target_root = console_root / 'dist'
    target_root.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source_path, target_root / 'index.html')


def _ensure_workspace_directories() -> None:
    _preflight_scripts(_script_plan(backfill_only=False))
    _preflight_environment()
    (WORKSPACE_ROOT / 'datalake').mkdir(parents=True, exist_ok=True)
    (RUNTIME_ROOT / 'cache_payloads').mkdir(parents=True, exist_ok=True)
    (RUNTIME_ROOT / 'data-update').mkdir(parents=True, exist_ok=True)
    (RUNTIME_ROOT / 'env').mkdir(parents=True, exist_ok=True)
    (RUNTIME_ROOT / 'logs').mkdir(parents=True, exist_ok=True)
    (RUNTIME_ROOT / 'package_venvs').mkdir(parents=True, exist_ok=True)
    (RUNTIME_ROOT / 'runtime').mkdir(parents=True, exist_ok=True)
    (RUNTIME_ROOT / 'scripts').mkdir(parents=True, exist_ok=True)
    (RUNTIME_ROOT / 'store').mkdir(parents=True, exist_ok=True)
    _install_scripts(_script_plan(backfill_only=False), include_environment=True)


def _preflight_environment() -> None:
    env_path = RUNTIME_ROOT / "env" / "markethub.env"
    _check_install_path(env_path.parent, directory=True, optional=True)
    _check_install_path(env_path, optional=True)
    if env_path.exists():
        return
    # Bash sources this file, but Python readers split on '=' and retain
    # literal quotes and escapes. Require paths both can read verbatim.
    for path in (WORKSPACE_ROOT, _venv_python_executable(), RUNTIME_ROOT):
        value = path.as_posix()
        if os.name == "nt" and re.match(r"^[A-Za-z]:/", value):
            value = value[2:]
        if not re.fullmatch(r"[\w./@%+,=-]+", value):
            raise ValueError(f"Path cannot be represented safely in markethub.env: {path!r}")


def _write_default_environment(env_path: Path) -> None:
    # The staged file is created privately, including while the password is written.
    fd = os.open(env_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        stream.write("\n".join(
            [
                "MARKETHUB_HOST=127.0.0.1",
                "MARKETHUB_PORT=8803",
                f"MARKETHUB_CODE_ROOT={WORKSPACE_ROOT.as_posix()}",
                f"MARKETHUB_PYTHON={_venv_python_executable().as_posix()}",
                f"MARKETHUB_DATA_ROOT={(RUNTIME_ROOT / 'store').as_posix()}",
                "MARKETHUB_DB_HOST=localhost",
                "MARKETHUB_DB_PORT=5432",
                "MARKETHUB_DB_NAME=markethub",
                "MARKETHUB_DB_USER=markethub",
                f"MARKETHUB_DB_PASSWORD={secrets.token_urlsafe(24)}",
                f"MARKETHUB_RUNTIME_ROOT={RUNTIME_ROOT.as_posix()}",
                f"MARKETHUB_LOG_ROOT={(RUNTIME_ROOT / 'logs').as_posix()}",
                f"MARKETHUB_DATA_UPDATE_ROOT={(RUNTIME_ROOT / 'data-update').as_posix()}",
                f"QUOTEMUX_RUNTIME_ROOT={(RUNTIME_ROOT / 'runtime').as_posix()}",
                f"QUOTEMUX_CACHE_PAYLOAD_ROOT={(RUNTIME_ROOT / 'cache_payloads').as_posix()}",
                f"QUOTEMUX_PACKAGE_VENV_ROOT={(RUNTIME_ROOT / 'package_venvs').as_posix()}",
                "",
            ]
        ))


BACKFILL_SCRIPTS = (
    "atomic_stock_finance.py",
    "backfill_contracts.py",
    "backfill_source_approval.py",
    "backfill_phields.py",
    "backfill_stock_money_flow.py",
    "backfill_stock_market_indicators.py",
    "backfill_stock_price_band.py",
    "run_stock_backfill_pair.py",
    "run_stock_money_flow_backfill.sh",
    "run_stock_market_indicators_after_money_flow_backfill.sh",
    "run_stock_market_indicators_backfill.sh",
    "run_stock_price_band_backfill.sh",
)
DAILY_SCRIPTS = (
    "global-data-update.sh",
    "global-data-update-with-health.sh",
    "resolve_closed_trading_day.py",
    "data-health-check.sh",
    "publication_health_gate.py",
    "stock-intraday-capture-with-health.sh",
    "stock-suspension-eligibility-reconcile.sh",
    "reconcile_task_center.py",
)


def _script_plan(*, backfill_only: bool) -> list[tuple[Path, Path, int]]:
    source = MARKETHUB_ROOT / "scripts"
    scripts = RUNTIME_ROOT / "scripts"
    publisher = RUNTIME_ROOT / "publisher"
    plan = [(source / "maintenance" / name, scripts / name, 0o755) for name in BACKFILL_SCRIPTS]
    if not backfill_only:
        plan.extend((source / "dailyupdate" / name, scripts / name, 0o755) for name in DAILY_SCRIPTS)
        plan.extend([
            (source / "local/monitor_stock_backfill_chain.sh", scripts / "monitor_stock_backfill_chain.sh", 0o755),
            (source / "maintenance/reconcile_stock_intraday_suspensions.py",
             scripts / "reconcile-stock-intraday-suspensions.py", 0o755),
            (source / "publisher/publish_stock_daily_parquet.py", publisher / "publish_stock_daily_parquet.py", 0o755),
            (source / "publisher/stock_daily_partition_lifecycle.py", publisher / "stock_daily_partition_lifecycle.py", 0o644),
        ])
    return plan


def _check_install_path(path: Path, *, directory: bool = False, optional: bool = False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return
        raise
    # Reject links (including dangling links and Windows directory junctions).
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Unsafe installation path: {path}")


def _preflight_scripts(plan: list[tuple[Path, Path, int]]) -> None:
    for directory in {MARKETHUB_ROOT, MARKETHUB_ROOT / "scripts", *(src.parent for src, _, _ in plan)}:
        _check_install_path(directory, directory=True)
    for directory in {RUNTIME_ROOT, *(dest.parent for _, dest, _ in plan)}:
        _check_install_path(directory, directory=True, optional=True)
    for src, dest, _ in plan:
        _check_install_path(src)
        _check_install_path(dest, optional=True)


def _install_scripts(plan: list[tuple[Path, Path, int]], *, include_environment: bool = False) -> None:
    # This is exception recovery for a single installer, not an atomic switch
    # for concurrent readers. Stage beside each target so replace stays local.
    _preflight_scripts(plan)
    staging: dict[Path, Path] = {}
    prepared: list[tuple[Path, Path, Path | None]] = []
    failed_restores = []
    try:
        for src, dest, mode in plan:
            if dest.parent not in staging:
                dest.parent.mkdir(parents=True, exist_ok=True)
                staging[dest.parent] = Path(tempfile.mkdtemp(prefix=".install-", dir=dest.parent))
            directory = staging[dest.parent]
            staged = directory / dest.name
            shutil.copyfile(src, staged)
            if os.name != "nt":
                staged.chmod(mode)
            backup = None
            if dest.exists():
                backup = directory / (dest.name + ".previous")
                if os.name == "posix":
                    # Keep the original inode, including its uid/gid, ACL and mode.
                    os.link(dest, backup)
                else:
                    shutil.copy2(dest, backup)
            prepared.append((staged, dest, backup))

        env_path = RUNTIME_ROOT / "env/markethub.env"
        if include_environment and not env_path.exists():
            _preflight_environment()
            directory = Path(tempfile.mkdtemp(prefix=".install-", dir=env_path.parent))
            staging[env_path.parent] = directory
            staged = directory / env_path.name
            _write_default_environment(staged)
            prepared.append((staged, env_path, None))

        try:
            for staged, dest, _ in prepared:
                os.replace(staged, dest)
        except BaseException as error:
            for staged, dest, backup in reversed(prepared):
                if staged.exists():  # This replacement never happened.
                    continue
                try:
                    if backup is None:
                        dest.unlink()
                    else:
                        os.replace(backup, dest)
                except OSError:
                    failed_restores.append(dest)
            if failed_restores:
                raise RuntimeError(f"Could not restore {failed_restores}; backups retained in {staging}") from error
            raise
    finally:
        if not failed_restores:
            for directory in staging.values():
                shutil.rmtree(directory)


def _install_runtime_scripts() -> None:
    _install_scripts(_script_plan(backfill_only=False))


def _install_stock_backfill_scripts() -> None:
    _install_scripts(_script_plan(backfill_only=True))


def _build_console() -> None:
    build_script = MARKETHUB_ROOT / "services" / "markethub_console" / "scripts" / "build.ps1"
    if sys.platform.startswith("win"):
        subprocess.run(["powershell", "-ExecutionPolicy", "Bypass", "-File", str(build_script)], check=True)
        return
    subprocess.run(["pwsh", "-ExecutionPolicy", "Bypass", "-File", str(build_script)], check=True)


def _verify_install(python_executable: Path) -> None:
    subprocess.run([str(python_executable), "-I", "-c", "import quotemux; import fastapi"],
                   env=_install_env(python_executable), check=True)


def _install_all_packages(python_executable: Path) -> None:
    subprocess.run(
        [str(python_executable), str(MARKETHUB_ROOT / "scripts" / "deploy" / "install_all_packages.py")],
        cwd=str(WORKSPACE_ROOT), env=_install_env(python_executable), check=True,
    )


def _bootstrap_database(python_executable: Path) -> None:
    if os.getenv("MARKETHUB_SKIP_DATABASE_BOOTSTRAP", "") == "1":
        return
    subprocess.run([str(python_executable), str(MARKETHUB_ROOT / "scripts" / "deploy" / "bootstrap_database.py")], cwd=str(WORKSPACE_ROOT), check=True)


def _ensure_database_service(python_executable: Path) -> None:
    if os.getenv("MARKETHUB_SKIP_DATABASE_SERVICE_INSTALL", "") == "1":
        return
    subprocess.run([str(python_executable), str(MARKETHUB_ROOT / "scripts" / "deploy" / "install_database_service.py")], cwd=str(WORKSPACE_ROOT), check=True)


def _print_next_steps(python_executable: Path) -> None:
    print(f"Python: {python_executable}")
    print("启动命令:")
    print(f"  {python_executable} {MARKETHUB_ROOT / 'scripts' / 'deploy' / 'run_api.py'}")
    print("启动后访问: http://127.0.0.1:8803/admin")
    print("然后点击: 安装或更新全部 Packages")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="安装 MarketHub")
    parser.add_argument(
        "--stock-backfill-scripts-only",
        action="store_true",
        help="只安装资金流、市场指标和价格带补数脚本",
    )
    if parser.parse_args().stock_backfill_scripts_only:
        _install_stock_backfill_scripts()
    else:
        main()
