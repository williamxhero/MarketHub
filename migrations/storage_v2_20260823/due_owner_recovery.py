"""Install the pinned failed-owner readback routes with a guarded API cutover."""

from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple
from urllib.parse import urlencode, urlsplit

_RECOVERY_SOCKET_MARK: int | None = None


def require(ok: bool, message: str = "recovery gate refused") -> None:
    if not ok:
        raise RuntimeError(message)


def identity(st: os.stat_result) -> tuple[int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_nlink, st.st_ctime_ns


def exact_file(path: Path, links: int = 1) -> tuple[tuple[int, int, int, int], bytes]:
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_nlink == links, f"unsafe file: {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        opened = os.fstat(fd)
        require(identity(opened) == identity(st), f"file changed while opening: {path}")
        data = b""
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            data += block
            require(len(data) <= 1024 * 1024, f"file too large: {path}")
        require(identity(os.fstat(fd)) == identity(st) == identity(path.lstat()), f"file changed while reading: {path}")
        return identity(st), data
    finally:
        os.close(fd)


def load_settings(env: Path, user: str) -> dict[str, str]:
    keys = (
        "MARKETHUB_RUNTIME_ROOT", "MARKETHUB_DATA_UPDATE_ROOT", "MARKETHUB_OWNER_STATE_PATH",
        "MARKETHUB_DUE_CAPTURE_PENDING_PATH", "MARKETHUB_GLOBAL_UPDATE_LOCK_PATH",
        "MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK",
        "MARKETHUB_DB_HOST", "MARKETHUB_DB_PORT", "MARKETHUB_DB_NAME",
        "MARKETHUB_DB_USER", "MARKETHUB_DB_PASSWORD",
    )
    script = 'set -a; . "$1" >&2; set +a; shift; for k in "$@"; do printf "%s\\0%s\\0" "$k" "${!k-}"; done'
    result = subprocess.run(
        ["/usr/sbin/runuser", "-u", user, "--", "/bin/bash", "--noprofile", "--norc", "-euc", script, "_", str(env), *keys],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={"PATH": "/usr/bin:/bin"},
    )
    parts = result.stdout.split(b"\0")
    require(len(parts) % 2 == 1 and parts[-1] == b"", "invalid deployment environment readback")
    return {parts[i].decode(): parts[i + 1].decode() for i in range(0, len(parts) - 1, 2)}


def marker_snapshot(runtime: Path, settings: dict[str, str]) -> tuple[str, tuple, tuple]:
    data_root = runtime / "data-update"
    marker = data_root / "pending-due-owner"
    expected = {
        "MARKETHUB_RUNTIME_ROOT": str(runtime),
        "MARKETHUB_DATA_UPDATE_ROOT": str(data_root),
        "MARKETHUB_DUE_CAPTURE_PENDING_PATH": str(marker),
    }
    for key, value in expected.items():
        require(settings.get(key) in (None, "", value), f"unexpected {key}")
    require(settings.get("MARKETHUB_OWNER_STATE_PATH") in (None, "", str(marker)), "unexpected owner path")
    for extra in (runtime / "audit/pending-due-owner", data_root / "pending-required-owner",
                  runtime / "audit/pending-required-owner"):
        require(not extra.exists() and not extra.is_symlink(), "unexpected additional owner marker")
    marker_id, marker_data = exact_file(marker, links=2)
    require(re.fullmatch(rb"due-owner\.[A-Za-z0-9]{10}\n", marker_data), "invalid due-owner marker")
    owner = marker_data[:-1].decode("ascii")
    owner_path = data_root / owner / "owner"
    owner_id, owner_data = exact_file(owner_path, links=2)
    require(marker_id == owner_id and marker_data == owner_data, "owner hard-link identity mismatch")
    return owner, (marker_id, hashlib.sha256(marker_data).hexdigest(), marker_data), (owner_id, owner_data)


def lock_paths(runtime: Path, settings: dict[str, str] | None = None) -> list[Path]:
    settings = settings or {}
    values = (
        ("MARKETHUB_GLOBAL_UPDATE_LOCK_PATH", runtime / "locks/global-data-update.lock"),
        ("MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK", runtime / "audit/stock-bar-maintenance.lock"),
    )
    out = []
    for key, expected in values:
        value = settings.get(key) or str(expected)
        path = Path(value)
        require(path == expected and path.is_absolute(), f"unexpected lock path: {key}")
        out.append(path)
    return out


def json_get(base: str, path: str) -> tuple[int, object]:
    target = urlsplit(base)
    require(target.scheme == "http" and target.hostname in ("127.0.0.1", "localhost")
            and target.port == 8803 and target.path == "/api/health", "health URL must target local MarketHub API")
    conn = http.client.HTTPConnection("127.0.0.1", 8803, timeout=30)
    try:
        if _RECOVERY_SOCKET_MARK is not None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            conn.sock = sock
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_MARK, _RECOVERY_SOCKET_MARK)
            sock.settimeout(30)
            sock.connect(("127.0.0.1", 8803))
        conn.request("GET", path, headers={"Cache-Control": "no-cache"})
        response = conn.getresponse()
        payload = response.read(4 * 1024 * 1024)
        require(len(payload) < 4 * 1024 * 1024, "API response too large")
        try:
            value = json.loads(payload)
        except Exception:
            value = payload.decode("utf-8", "replace")
        return response.status, value
    finally:
        conn.close()


def health(base: str, expected: str | None = None) -> dict:
    deadline = time.monotonic() + 30
    while True:
        try:
            status, payload = json_get(base, "/api/health")
            break
        except (ConnectionRefusedError, ConnectionResetError, http.client.RemoteDisconnected):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)
    require(status == 200 and isinstance(payload, dict) and payload.get("status") == "ok", "health failed")
    require(expected is None or payload.get("version") == expected, "health release identity mismatch")
    return payload


def drain(settings: dict[str, str], check_api_transactions: bool = False) -> None:
    env = {
        "PATH": "/usr/bin:/bin",
        "PGHOST": settings.get("MARKETHUB_DB_HOST") or "127.0.0.1",
        "PGPORT": settings.get("MARKETHUB_DB_PORT") or "5432",
        "PGDATABASE": settings.get("MARKETHUB_DB_NAME") or "markethub",
        "PGUSER": settings.get("MARKETHUB_DB_USER") or "markethub",
        "PGPASSWORD": settings.get("MARKETHUB_DB_PASSWORD") or "",
        "PGCONNECT_TIMEOUT": "5",
        "PGOPTIONS": "-c default_transaction_read_only=on -c statement_timeout=5000",
    }
    sql = """BEGIN READ ONLY;
SHOW transaction_read_only;
SELECT NOT EXISTS (SELECT 1 FROM capability_capture_runs WHERE status='running');
SELECT NOT EXISTS (SELECT 1 FROM admin_adj_factor_warmup_tasks WHERE status IN ('queued','running'));
"""
    if check_api_transactions:
        sql += """SELECT NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE usename=current_user
              AND pid<>pg_backend_pid() AND state<>'idle');
"""
    result = subprocess.run(
        ["/usr/bin/psql", "-X", "-qAtw", "-v", "ON_ERROR_STOP=1"], input=sql + "ROLLBACK;\n",
        env=env, text=True, capture_output=True, timeout=25, check=True, cwd="/",
    )
    require(result.stdout.splitlines() == ["on", "t", "t"] + (["t"] if check_api_transactions else []),
            "active captures, warmup tasks or database transactions remain")


def terminal_reads(base: str, owner: str) -> dict:
    status, owner_row = json_get(base, f"/api/admin/due-capture-owners/{owner}/failed-terminal")
    require(status == 200 and isinstance(owner_row, dict), "owner failed-terminal route did not return 200 JSON")
    detail = owner_row.get("detail_json")
    require(isinstance(detail, dict) and detail.get("due_capture_owner") == owner
            and detail.get("mode") == "scheduled" and owner_row.get("capability_id") == "concepts.quotes.daily"
            and owner_row.get("status") == "failed", "owner terminal mismatch")
    run_id = owner_row.get("id")
    planned = owner_row.get("planned_time")
    require(isinstance(run_id, int) and isinstance(planned, str), "owner terminal identity missing")
    query = urlencode({"due_owner": owner, "planned_time": planned})
    status, run_row = json_get(base, f"/api/admin/capture-runs/{run_id}/failed-terminal?{query}")
    require(status == 200 and run_row == owner_row, "run failed-terminal route did not match owner readback")
    return owner_row


def snapshot_release(app: Path, env: Path, unit_path: Path) -> dict:
    current = app / "current"
    current_stat = current.lstat()
    require(stat.S_ISLNK(current_stat.st_mode), "current must be a symlink")
    target = current.resolve(strict=True)
    require(target.parent == app / "releases", "current target must be an app release")
    env_id, env_bytes = exact_file(env)
    unit_id, unit_bytes = exact_file(unit_path)
    inputs_id, inputs_bytes = exact_file(target / "release-inputs.json")
    return {
        "current_id": identity(current_stat), "target": str(target), "target_id": identity(target.stat()),
        "env_id": env_id, "env_hash": hashlib.sha256(env_bytes).hexdigest(),
        "unit_id": unit_id, "unit_hash": hashlib.sha256(unit_bytes).hexdigest(),
        "inputs_id": inputs_id, "inputs_hash": hashlib.sha256(inputs_bytes).hexdigest(),
        "inputs": json.loads(inputs_bytes), "unit": unit_bytes,
    }


def verify_snapshot(app: Path, env: Path, unit_path: Path, baseline: dict) -> None:
    now = snapshot_release(app, env, unit_path)
    for key in ("current_id", "target", "target_id", "env_id", "env_hash", "unit_id", "unit_hash", "inputs_id", "inputs_hash"):
        require(now[key] == baseline[key], f"deployment baseline changed: {key}")


def atomic_write(path: Path, data: bytes, ref: os.stat_result, on_replace=None) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp = Path(temp_name)
    try:
        os.fchown(fd, ref.st_uid, ref.st_gid)
        os.fchmod(fd, stat.S_IMODE(ref.st_mode))
        with os.fdopen(fd, "wb", closefd=True) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            require(identity(path.lstat()) == identity(ref), "destination changed before replacement")
            os.replace(temp, path)
            if on_replace is not None:
                on_replace(identity(os.fstat(stream.fileno())))
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def update_release_env(original: bytes, old: Path, new: Path) -> bytes:
    fields = {
        b"MARKETHUB_RELEASE": old.name.encode(),
        b"MARKETHUB_CODE_ROOT": bytes(old),
        b"QUOTEMUX_PACKAGE_REPO_SPEC": bytes(old / "QuoteMux_Packages"),
        b"PYTHONPATH": b":".join(bytes(old / part) for part in (
            "MarketHub/services/markethub_api", "QuoteMux/src", "MarketHub/services/markethub_api/src")),
    }
    seen = set()
    lines = original.splitlines(keepends=True)
    for index, line in enumerate(lines):
        key, sep, value = line.rstrip(b"\r\n").partition(b"=")
        if key not in fields:
            continue
        allowed = {fields[key]}
        if key != b"MARKETHUB_RELEASE":
            allowed.add(fields[key].replace(bytes(old), bytes(old.parent.parent / "current")))
        require(key not in seen and sep and value in allowed, "ambiguous or stale release environment")
        seen.add(key)
        replacement = new.name.encode() if key == b"MARKETHUB_RELEASE" else value.replace(bytes(old), bytes(new))
        lines[index] = key + sep + replacement + line[len(key + sep + value):]
    return b"".join(lines)


def update_unit(original: bytes, app: Path, release: str) -> bytes:
    text = original.decode("utf-8")
    replacements = {
        "MARKETHUB_RELEASE": f"Environment=MARKETHUB_RELEASE={release}",
        "PYTHONPATH": f"Environment=PYTHONPATH={app}/current/MarketHub/services/markethub_api:{app}/current/QuoteMux/src:{app}/current/MarketHub/services/markethub_api/src",
        "QUOTEMUX_PACKAGE_REPO_SPEC": f"Environment=QUOTEMUX_PACKAGE_REPO_SPEC={app}/current/QuoteMux_Packages",
    }
    lines = text.splitlines(keepends=True)
    for key, replacement in replacements.items():
        indices = [i for i, line in enumerate(lines) if line.startswith(f"Environment={key}=")]
        require(len(indices) == 1, f"service unit must contain exactly one {key}")
        eol = "\r\n" if lines[indices[0]].endswith("\r\n") else "\n" if lines[indices[0]].endswith("\n") else ""
        lines[indices[0]] = replacement + eol
    return "".join(lines).encode("utf-8")


def run_systemctl(*args: str) -> None:
    subprocess.run(["systemctl", *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _delete_nft_table(table: str) -> None:
    require(re.fullmatch(r"qr265_[io]_[0-9a-f]{16}", table), "invalid temporary nft table identity")
    nft = shutil.which("nft", path="/usr/sbin:/usr/bin")
    require(nft is not None, "nftables command disappeared during recovery")
    subprocess.run([nft, "delete", "table", "inet", table], check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def reset_failed_if_empty(unit_name: str, root: Path = Path("/sys/fs/cgroup")) -> None:
    pid = subprocess.check_output(
        ["systemctl", "show", "--property=MainPID", "--value", unit_name], text=True
    ).strip()
    require(pid == "0", "failed unit still has a main process")
    events = root / "system.slice" / unit_name / "cgroup.events"
    try:
        require("populated 0" in events.read_text().splitlines(), "failed unit still has processes")
    except FileNotFoundError:
        require((root / "system.slice/cgroup.events").is_file() and not events.parent.exists(),
                "cannot confirm failed unit control group removal")
    run_systemctl("reset-failed", unit_name)


def verify_stopped_threads(unit_name: str) -> None:
    group = subprocess.check_output(
        ["systemctl", "show", "--property=ControlGroup", "--value", unit_name], text=True
    ).strip()
    require(group == f"/system.slice/{unit_name}", "unexpected API control group")
    directory = Path("/sys/fs/cgroup") / group[1:]
    require(not any(p.is_dir() for p in directory.iterdir()), "unexpected API child control group")
    threads = directory / "cgroup.threads"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        ids = set(threads.read_text().split())
        if ids and all(Path(f"/proc/{tid}/status").read_text().split("State:", 1)[1].split()[0] == "T"
                       for tid in ids) and ids == set(threads.read_text().split()):
            return
        time.sleep(0.05)
    raise RuntimeError("API threads did not all stop")


def install_ingress_gate() -> str:
    global _RECOVERY_SOCKET_MARK
    nft = shutil.which("nft", path="/usr/sbin:/usr/bin")
    require(nft is not None, "nftables is required for the temporary API ingress gate")
    ingress_table = f"qr265_i_{secrets.token_hex(8)}"
    mark = f"0x{(secrets.randbits(31) or 1):08x}"
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_MARK, int(mark, 16))
    finally:
        probe.close()
    ingress_rules = (
        f"add table inet {ingress_table}\n"
        f"add chain inet {ingress_table} output {{ type filter hook output priority -10; policy accept; }}\n"
        f"add chain inet {ingress_table} input {{ type filter hook input priority -10; policy accept; }}\n"
        f"add rule inet {ingress_table} output ip daddr 127.0.0.1 tcp dport 8803 meta mark {mark} ct mark set {mark}\n"
        f"add rule inet {ingress_table} input tcp dport 8803 ct mark {mark} accept\n"
        f"add rule inet {ingress_table} input tcp dport 8803 drop\n"
    )
    subprocess.run([nft, "-f", "-"], input=ingress_rules, text=True, check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    _RECOVERY_SOCKET_MARK = int(mark, 16)
    return ingress_table


def verify_ingress_gate(table: str) -> None:
    nft = shutil.which("nft", path="/usr/sbin:/usr/bin")
    require(nft is not None, "nftables unavailable")
    observed = subprocess.check_output([nft, "list", "table", "inet", table], text=True)
    mark = f"0x{_RECOVERY_SOCKET_MARK:08x}"
    require("dport 8803 drop" in observed and f"ct mark {mark} accept" in observed
            and f"meta mark {mark} ct mark set {mark}" in observed, "API ingress gate did not read back")


def remove_ingress_gate(table: str) -> None:
    global _RECOVERY_SOCKET_MARK
    _delete_nft_table(table)
    _RECOVERY_SOCKET_MARK = None


class RecoveryDropin(NamedTuple):
    path: Path
    identity: tuple[int, int, int, int]
    gate_path: Path
    gate_identity: tuple[int, int, int, int]
    created_directory: bool


def _install_owned_file(path: Path, data: bytes) -> tuple[int, int, int, int]:
    temporary = path.parent / f".{path.name}.{os.getpid()}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    linked_identity: tuple[int, int] | None = None
    try:
        pending = memoryview(data)
        while pending:
            pending = pending[os.write(fd, pending):]
        os.fsync(fd)
        os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o644)
        st = os.fstat(fd)
        os.link(temporary, path, follow_symlinks=False)
        linked_identity = (st.st_dev, st.st_ino)
        temporary.unlink()
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        st = path.lstat()
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, "recovery file install failed")
        return identity(st)
    except Exception:
        try:
            current = path.lstat()
            if linked_identity == (current.st_dev, current.st_ino):
                path.unlink()
        except FileNotFoundError:
            pass
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(fd)


def install_recovery_dropin(unit_name: str, root: Path | None = None) -> RecoveryDropin:
    require(re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", unit_name), "invalid systemd unit name")
    required_owner = 0 if root is None else os.geteuid()
    root = root or Path("/run/systemd/system")
    root_stat = root.lstat()
    require(stat.S_ISDIR(root_stat.st_mode) and root_stat.st_uid == required_owner
            and stat.S_IMODE(root_stat.st_mode) & 0o022 == 0, "systemd runtime directory is unsafe")
    directory = root / f"{unit_name}.d"
    created_directory = False
    try:
        directory_stat = directory.lstat()
        require(stat.S_ISDIR(directory_stat.st_mode) and directory_stat.st_uid == required_owner
                and stat.S_IMODE(directory_stat.st_mode) & 0o022 == 0,
                "systemd runtime drop-in path is unsafe")
    except FileNotFoundError:
        directory.mkdir(mode=0o755)
        directory.chmod(0o755)
        created_directory = True
    require(stat.S_IMODE(directory.stat().st_mode) & 0o001, "API cannot traverse gate directory")
    path = directory / "90-qr265-due-owner-recovery.conf"
    gate_path = directory / "90-qr265-due-owner-recovery.active"
    gate_identity: tuple[int, int, int, int] | None = None
    try:
        gate_identity = _install_owned_file(gate_path, b"QR265 due-owner recovery request gate\n")
        data = (
            b"[Service]\n"
            b"KillSignal=SIGKILL\n"
            b"KillMode=control-group\nSuccessExitStatus=SIGKILL\nRestart=no\n"
            b"Environment=MARKETHUB_DUE_OWNER_RECOVERY_SKIP_STARTUP_WORK=1\n"
            + f"Environment=MARKETHUB_DUE_OWNER_RECOVERY_GATE_FILE={gate_path}\n".encode("utf-8")
        )
        dropin_identity = _install_owned_file(path, data)
        return RecoveryDropin(path, dropin_identity, gate_path, gate_identity, created_directory)
    except Exception:
        try:
            current = gate_path.lstat()
            if gate_identity is not None and identity(current) == gate_identity:
                gate_path.unlink()
        except FileNotFoundError:
            pass
        if created_directory:
            try:
                directory.rmdir()
            except OSError:
                pass
        raise


def _remove_owned_file(path: Path, expected: tuple[int, int, int, int]) -> None:
    try:
        current = path.lstat()
    except FileNotFoundError:
        return
    require(stat.S_ISREG(current.st_mode) and identity(current) == expected,
            "recovery file changed; refusing to remove it")
    path.unlink()


def remove_recovery_dropin_config(value: RecoveryDropin) -> None:
    _remove_owned_file(value.path, value.identity)


def remove_recovery_gate(value: RecoveryDropin) -> None:
    _remove_owned_file(value.gate_path, value.gate_identity)
    if value.created_directory:
        try:
            value.gate_path.parent.rmdir()
        except OSError:
            pass


def remove_recovery_dropin(value: RecoveryDropin) -> None:
    remove_recovery_dropin_config(value)
    remove_recovery_gate(value)


def verify_recovery_stop_policy(unit_name: str) -> None:
    signal_name = subprocess.check_output(
        ["systemctl", "show", "--property=KillSignal", "--value", unit_name], text=True
    ).strip()
    require(signal_name in ("9", "SIGKILL"), "effective recovery KillSignal is not SIGKILL")
    kill_mode = subprocess.check_output(
        ["systemctl", "show", "--property=KillMode", "--value", unit_name], text=True
    ).strip()
    success = subprocess.check_output(
        ["systemctl", "show", "--property=SuccessExitStatus", "--value", unit_name], text=True
    ).split()
    require(any(value in success for value in ("KILL", "SIGKILL", "9/KILL")), "SIGKILL is not a successful stop")
    require(kill_mode == "control-group", "effective recovery KillMode is not control-group")
    restart = subprocess.check_output(
        ["systemctl", "show", "--property=Restart", "--value", unit_name], text=True
    ).strip()
    require(restart == "no", "recovery Restart policy is not disabled")


def verify_recovery_unit_environment(unit_name: str, gate_file: Path) -> None:
    unset = subprocess.check_output(
        ["systemctl", "show", "--property=UnsetEnvironment", "--value", unit_name], text=True
    )
    prefix = "MARKETHUB_DUE_OWNER_RECOVERY_"
    require(prefix not in unset, "systemd unsets recovery environment")
    files = subprocess.check_output(
        ["systemctl", "show", "--property=EnvironmentFiles", "--value", unit_name], text=True
    )
    for line in files.splitlines():
        match = re.fullmatch(r"(/[A-Za-z0-9_./-]+) \(ignore_errors=(?:yes|no)\)", line)
        require(match is not None, "unsupported systemd EnvironmentFile")
        require(prefix.encode() not in exact_file(Path(match[1]))[1], "EnvironmentFile overrides recovery")
    raw = subprocess.check_output(
        ["systemctl", "show", "--property=Environment", "--value", unit_name], text=True
    ).strip()
    entries = raw.split()
    for key, value in (
        ("MARKETHUB_DUE_OWNER_RECOVERY_SKIP_STARTUP_WORK", "1"),
        ("MARKETHUB_DUE_OWNER_RECOVERY_GATE_FILE", str(gate_file)),
    ):
        matches = [item for item in entries if item.startswith(f"{key}=")]
        require(matches == [f"{key}={value}"], f"effective recovery environment is missing or ambiguous: {key}")


def verify_recovery_unit_environment_removed(unit_name: str) -> None:
    raw = subprocess.check_output(
        ["systemctl", "show", "--property=Environment", "--value", unit_name], text=True
    ).strip()
    entries = raw.split()
    require(not any(item.startswith("MARKETHUB_DUE_OWNER_RECOVERY_SKIP_STARTUP_WORK=")
                    or item.startswith("MARKETHUB_DUE_OWNER_RECOVERY_GATE_FILE=") for item in entries),
            "temporary recovery environment remains in the effective unit")


def verify_recovery_process(unit_name: str, gate_file: Path) -> None:
    pid_text = subprocess.check_output(
        ["systemctl", "show", "--property=MainPID", "--value", unit_name], text=True
    ).strip()
    require(pid_text.isdigit() and int(pid_text) > 1, "recovery API process has no main PID")
    entries = Path(f"/proc/{pid_text}/environ").read_bytes().split(b"\0")
    require(b"MARKETHUB_DUE_OWNER_RECOVERY_SKIP_STARTUP_WORK=1" in entries,
            "recovery API process did not receive startup-work restriction")
    require(f"MARKETHUB_DUE_OWNER_RECOVERY_GATE_FILE={gate_file}".encode() in entries,
            "recovery API process did not receive the temporary request gate")


def run(app: Path, runtime: Path, env: Path, health_url: str, release: str, service: str,
        user: str, archive_digest: str, stage: Path, commits: dict[str, str]) -> None:
    require(os.geteuid() == 0, "recovery cutover requires root")
    require(pwd.getpwnam(user).pw_uid != 0, "service user must be unprivileged")
    for path in (app, runtime, env, stage):
        require(path.is_absolute() and path.resolve(strict=True) == path, f"non-canonical path: {path}")
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", release), "invalid release name")
    require(re.fullmatch(r"[0-9a-f]{64}", archive_digest), "invalid archive digest")
    require(set(commits) == {"market_hub_commit", "quote_mux_commit", "quote_mux_packages_commit"}
            and all(re.fullmatch(r"[0-9a-f]{40}", x) for x in commits.values()), "invalid source pins")
    inputs = json.loads((stage / "release-inputs.json").read_bytes())
    require(inputs == commits, "archive source pins do not match requested pins")
    for path in (stage / "MarketHub/migrations/storage_v2_20260823/install_release_linux.sh",
                 stage / "MarketHub/migrations/storage_v2_20260823/due_owner_recovery.py",
                 stage / "QuoteMux/src/quotemux/store/capture.py", stage / "QuoteMux_Packages/pyproject.toml"):
        require(path.is_file() and not path.is_symlink(), f"pinned archive input missing: {path}")
    admin = stage / "MarketHub/services/markethub_api/src/routers/admin.py"
    require(admin.is_file() and b"failed-terminal" in admin.read_bytes(), "pinned API routes are missing")
    main = stage / "MarketHub/services/markethub_api/src/main.py"
    require(main.is_file()
            and b"MARKETHUB_DUE_OWNER_RECOVERY_SKIP_STARTUP_WORK" in main.read_bytes()
            and b"MARKETHUB_DUE_OWNER_RECOVERY_GATE_FILE" in main.read_bytes(),
            "pinned API lacks the restricted startup and request mode")

    settings = load_settings(env, user)
    marker = marker_snapshot(runtime, settings)
    locks = lock_paths(runtime, settings)
    unit_name = service if service.endswith(".service") else f"{service}.service"
    require(re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", unit_name), "invalid systemd unit name")
    unit_path = Path(subprocess.check_output(["systemctl", "show", "--property=FragmentPath", "--value", unit_name], text=True).strip())
    require(unit_path.is_absolute() and unit_path.is_file(), "systemd unit file unavailable")
    baseline = snapshot_release(app, env, unit_path)
    previous_release = Path(baseline["target"]).name
    require(baseline["inputs"].get("quote_mux_packages_commit") == commits["quote_mux_packages_commit"],
            "package pin changed; recovery cannot rebuild package environments")
    require(not (app / "releases" / release).exists(), "target release already exists")
    expected_unit = update_unit(baseline["unit"], app, release)

    env_identity, original_env = exact_file(env)
    require(env_identity == baseline["env_id"] and hashlib.sha256(original_env).hexdigest() == baseline["env_hash"],
            "environment changed before recovery")
    next_env = update_release_env(original_env, Path(baseline["target"]), app / "releases" / release)
    expected_env = original_env
    def record_env_identity(installed):
        nonlocal env_identity
        env_identity = installed

    held = []
    for path in locks:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, f"unsafe lock: {path}")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append((fd, identity(st)))

    def verify_all(check_release: bool = True) -> None:
        require(marker_snapshot(runtime, settings) == marker, "owner marker changed during recovery")
        for path, (fd, original_id) in zip(locks, held):
            require(identity(os.fstat(fd)) == original_id and identity(path.lstat()) == original_id,
                    "cutover lock changed during recovery")
        env_id, env_bytes = exact_file(env)
        require(env_id == env_identity and env_bytes == expected_env,
                "deployment environment changed")
        if switched:
            require((app / "current").resolve(strict=True) == candidate, "candidate link changed")
            require(json.loads(exact_file(candidate / "release-inputs.json")[1]) == commits, "candidate pins changed")
            require(exact_file(unit_path)[1] == (expected_unit if unit_changed else baseline["unit"]),
                    "service unit changed")
        if check_release:
            verify_snapshot(app, env, unit_path, baseline)

    candidate = app / "releases" / release
    switched = False
    service_stopped = False
    service_frozen = False
    unit_changed = False
    pending_link: tuple[Path, tuple[int, int, int, int]] | None = None
    recovery_dropin: RecoveryDropin | None = None
    ingress_gate: str | None = None
    ingress_releasable = False
    try:
        verify_all()
        health(health_url, previous_release)
        drain(settings)
        verify_all()
        health(health_url, previous_release)
        drain(settings)
        verify_all()
        for root, dirs, files in os.walk(stage, followlinks=False):
            require(not any((Path(root) / name).is_symlink() for name in dirs + files), "archive contains link")
        shutil.copytree(stage, candidate, symlinks=False)
        manifest = {
            "release_name": release, "archive_sha256": archive_digest, "release_inputs": commits,
            "recovery_mode": True, "database_migrations": False, "created_unix": int(time.time()),
        }
        (candidate / "release-manifest.json").write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
        for root, dirs, files in os.walk(candidate):
            os.chown(root, pwd.getpwnam(user).pw_uid, pwd.getpwnam(user).pw_gid)
            for name in dirs + files:
                os.chown(Path(root) / name, pwd.getpwnam(user).pw_uid, pwd.getpwnam(user).pw_gid)
        verify_all()
        health(health_url, previous_release)
        drain(settings)
        verify_all()
        recovery_dropin = install_recovery_dropin(unit_name)
        run_systemctl("daemon-reload")
        verify_recovery_stop_policy(unit_name)
        verify_recovery_unit_environment(unit_name, recovery_dropin.gate_path)
        ingress_gate = install_ingress_gate()
        service_frozen = True
        run_systemctl("kill", "--signal=SIGSTOP", "--kill-who=all", unit_name)
        verify_stopped_threads(unit_name)
        verify_ingress_gate(ingress_gate)
        drain(settings, check_api_transactions=True)
        verify_all()
        run_systemctl("stop", unit_name)
        stopped_state = subprocess.check_output(["systemctl", "show", "--property=ActiveState", "--value", unit_name], text=True).strip()
        if stopped_state == "inactive":
            service_stopped = True
            service_frozen = False
        require(service_stopped, "service stop was not confirmed")
        verify_all()
        drain(settings, check_api_transactions=True)
        current = app / "current"
        link_tmp = app / "current.next"
        require(not link_tmp.exists() and not link_tmp.is_symlink(), "current.next already exists")
        os.symlink(candidate, link_tmp)
        pending_link = (link_tmp, identity(link_tmp.lstat()))
        verify_all()
        os.replace(link_tmp, current)
        pending_link = None
        switched = True
        verify_all(check_release=False)
        unit_ref = unit_path.stat()
        unit_changed = True
        atomic_write(unit_path, expected_unit, unit_ref)
        verify_all(check_release=False)
        if next_env != original_env:
            expected_env = next_env
            ref = env.lstat()
            require(identity(ref) == env_identity, "environment replaced before switch")
            atomic_write(env, next_env, ref, record_env_identity)
            observed_id, observed = exact_file(env)
            require(observed_id == env_identity and observed == next_env, "release environment write mismatch")
            verify_all(check_release=False)
        run_systemctl("daemon-reload")
        verify_recovery_stop_policy(unit_name)
        verify_recovery_unit_environment(unit_name, recovery_dropin.gate_path)
        verify_all(check_release=False)
        run_systemctl("start", unit_name)
        verify_recovery_process(unit_name, recovery_dropin.gate_path)
        health(health_url, release)
        service_stopped = False
        row = terminal_reads(health_url, marker[0])
        verify_all(check_release=False)
        remove_recovery_dropin_config(recovery_dropin)
        run_systemctl("daemon-reload")
        verify_recovery_unit_environment_removed(unit_name)
        verify_all(check_release=False)
        remove_ingress_gate(ingress_gate)
        ingress_gate = None
        remove_recovery_gate(recovery_dropin)
        recovery_dropin = None
        print(json.dumps({"status": "recovered_routes_active", "release": release,
                          "previous_release": previous_release, "owner": marker[0],
                          "run_id": row["id"], "planned_time": row["planned_time"],
                          "marker_sha256": marker[1][1], "archive_sha256": archive_digest,
                          "release_inputs": commits}, sort_keys=True), flush=True)
    except Exception:
        if service_frozen and not service_stopped:
            try:
                if subprocess.check_output(["systemctl", "show", "--property=ActiveState", "--value", unit_name], text=True).strip() in ("inactive", "failed"):
                    service_stopped = True
                    service_frozen = False
            except Exception:
                pass
        if not service_stopped and not switched and not unit_changed and recovery_dropin is not None:
            try:
                remove_recovery_dropin(recovery_dropin)
                recovery_dropin = None
                run_systemctl("daemon-reload")
                verify_all()
                if service_frozen:
                    run_systemctl("kill", "--signal=SIGCONT", "--kill-who=all", unit_name)
                    service_frozen = False
                health(health_url, previous_release)
                ingress_releasable = True
            except Exception as rollback_error:
                ingress_releasable = False
                print(f"recovery resume incomplete: {type(rollback_error).__name__}", file=sys.stderr, flush=True)
                raise RuntimeError("recovery failed and old service could not be resumed")
        elif switched or unit_changed or service_stopped or recovery_dropin is not None:
            try:
                current_service_state = subprocess.check_output(["systemctl", "show", "--property=ActiveState", "--value", unit_name], text=True).strip()
                if current_service_state != "inactive":
                    run_systemctl("stop", unit_name)
                    state = subprocess.check_output(
                        ["systemctl", "show", "--property=ActiveState", "--value", unit_name], text=True
                    ).strip()
                    if state == "failed":
                        reset_failed_if_empty(unit_name)
                        state = subprocess.check_output(
                            ["systemctl", "show", "--property=ActiveState", "--value", unit_name], text=True
                        ).strip()
                    require(state == "inactive", "rollback stop not confirmed")
                service_stopped = True
                current = app / "current"
                if switched:
                    temp_link = app / "current.rollback"
                    if temp_link.exists() or temp_link.is_symlink():
                        raise RuntimeError("rollback link already exists")
                    os.symlink(baseline["target"], temp_link)
                    os.replace(temp_link, current)
                    switched = False
                if expected_env != original_env:
                    observed_id, observed = exact_file(env)
                    ref = env.lstat()
                    require(observed_id == env_identity == identity(ref), "environment replaced before rollback")
                    if observed == next_env:
                        atomic_write(env, original_env, ref, record_env_identity)
                        observed_id, observed = exact_file(env)
                        require(observed_id == env_identity, "environment replaced during rollback")
                    require(observed == original_env, "refusing to overwrite changed environment")
                    expected_env = original_env
                if unit_changed:
                    atomic_write(unit_path, baseline["unit"], unit_path.stat())
                    unit_changed = False
                if recovery_dropin is not None:
                    remove_recovery_dropin(recovery_dropin)
                    recovery_dropin = None
                run_systemctl("daemon-reload")
                verify_all(check_release=False)
                run_systemctl("start", unit_name)
                service_stopped = False
                health(health_url, previous_release)
                ingress_releasable = True
            except Exception as rollback_error:
                ingress_releasable = False
                print(f"recovery rollback incomplete: {type(rollback_error).__name__}", file=sys.stderr, flush=True)
                raise RuntimeError("recovery failed and rollback could not be proven")
        raise
    finally:
        if not ingress_releasable:
            for table in (ingress_gate,):
                if table is not None:
                    print(f"temporary nft gate retained: {table}", file=sys.stderr, flush=True)
        if pending_link is not None:
            path, expected_id = pending_link
            try:
                if path.is_symlink() and identity(path.lstat()) == expected_id and path.resolve(strict=False) == candidate:
                    path.unlink()
            except OSError:
                pass
        if ingress_gate is not None and ingress_releasable:
            try:
                remove_ingress_gate(ingress_gate)
            except Exception as gate_error:
                print(f"temporary API ingress gate remains active: {ingress_gate}: {type(gate_error).__name__}",
                      file=sys.stderr, flush=True)
        for fd, _ in reversed(held):
            try:
                os.close(fd)
            except OSError:
                pass
        if candidate.exists() and not switched:
            shutil.rmtree(candidate)


def main(argv: list[str]) -> int:
    def deadline(_signum, _frame):
        raise TimeoutError("owner recovery deadline exceeded")

    signal.signal(signal.SIGALRM, deadline)
    signal.alarm(900)
    stage, app, runtime, env = map(Path, argv[:4])
    health_url, release, service, user, digest = argv[4:9]
    commits = dict(zip(("market_hub_commit", "quote_mux_commit", "quote_mux_packages_commit"), argv[9:12]))
    run(app, runtime, env, health_url, release, service, user, digest, stage, commits)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except Exception as exc:
        print(f"owner recovery refused: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(75)
