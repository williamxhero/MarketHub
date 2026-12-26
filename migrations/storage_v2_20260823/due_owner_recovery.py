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
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode, urlsplit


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
        ["runuser", "-u", user, "--", "/bin/bash", "--noprofile", "--norc", "-euc", script, "_", str(env), *keys],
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
    status, payload = json_get(base, "/api/health")
    require(status == 200 and isinstance(payload, dict) and payload.get("status") == "ok", "health failed")
    require(expected is None or payload.get("version") == expected, "health release identity mismatch")
    return payload


def drain(settings: dict[str, str]) -> None:
    import psycopg

    with psycopg.connect(
        host=settings.get("MARKETHUB_DB_HOST") or "127.0.0.1",
        port=int(settings.get("MARKETHUB_DB_PORT") or "5432"),
        dbname=settings.get("MARKETHUB_DB_NAME") or "markethub",
        user=settings.get("MARKETHUB_DB_USER") or "markethub",
        password=settings.get("MARKETHUB_DB_PASSWORD") or "",
        connect_timeout=5,
        options="-c default_transaction_read_only=on -c statement_timeout=5000",
    ) as conn:
        with conn.transaction():
            require(conn.execute("show transaction_read_only").fetchone() == ("on",),
                    "capture drain transaction is not read-only")
            row = conn.execute(
                "select 1 from capability_capture_runs where status='running' limit 1"
            ).fetchone()
            require(row is None, "active captures remain")


def terminal_reads(base: str, owner: str) -> dict:
    status, owner_row = json_get(base, f"/api/admin/due-capture-owners/{owner}/failed-terminal")
    require(status == 200 and isinstance(owner_row, dict), "owner failed-terminal route did not return 200 JSON")
    require(owner_row.get("due_capture_owner") == owner and owner_row.get("status") == "failed", "owner terminal mismatch")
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


def atomic_write(path: Path, data: bytes, ref: os.stat_result) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp = Path(temp_name)
    try:
        os.fchown(fd, ref.st_uid, ref.st_gid)
        os.fchmod(fd, stat.S_IMODE(ref.st_mode))
        with os.fdopen(fd, "wb", closefd=True) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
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


def enable_recovery_readonly(original: bytes) -> bytes:
    lines = original.decode("utf-8").splitlines(keepends=True)
    service_sections = [i for i, line in enumerate(lines) if line.strip() == "[Service]"]
    require(len(service_sections) == 1, "service unit must have one Service section")
    start = service_sections[0] + 1
    end = next((i for i in range(start, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    matches = [i for i in range(start, end) if lines[i].startswith("Environment=MARKETHUB_DUE_OWNER_RECOVERY_READONLY=")]
    require(len(matches) <= 1, "service unit has duplicate recovery mode settings")
    if matches:
        index = matches[0]
        eol = "\r\n" if lines[index].endswith("\r\n") else "\n" if lines[index].endswith("\n") else ""
        lines[index] = "Environment=MARKETHUB_DUE_OWNER_RECOVERY_READONLY=1" + eol
    else:
        lines.insert(end, "Environment=MARKETHUB_DUE_OWNER_RECOVERY_READONLY=1\n")
    return "".join(lines).encode("utf-8")


def run_systemctl(*args: str) -> None:
    subprocess.run(["systemctl", *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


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
    require(main.is_file() and b"MARKETHUB_DUE_OWNER_RECOVERY_READONLY" in main.read_bytes(),
            "pinned API lacks the restricted startup and request mode")

    settings = load_settings(env, user)
    marker = marker_snapshot(runtime, settings)
    locks = lock_paths(runtime, settings)
    unit_name = service if service.endswith(".service") else f"{service}.service"
    unit_path = Path(subprocess.check_output(["systemctl", "show", "--property=FragmentPath", "--value", unit_name], text=True).strip())
    require(unit_path.is_absolute() and unit_path.is_file(), "systemd unit file unavailable")
    baseline = snapshot_release(app, env, unit_path)
    previous_release = Path(baseline["target"]).name
    require(baseline["inputs"].get("quote_mux_packages_commit") == commits["quote_mux_packages_commit"],
            "package pin changed; recovery cannot rebuild package environments")
    require(not (app / "releases" / release).exists(), "target release already exists")
    expected_unit = update_unit(baseline["unit"], app, release)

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
        if check_release:
            verify_snapshot(app, env, unit_path, baseline)

    candidate = app / "releases" / release
    switched = False
    service_stopped = False
    unit_changed = False
    pending_link: tuple[Path, tuple[int, int, int, int]] | None = None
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
        service_stopped = True
        run_systemctl("stop", unit_name)
        require(subprocess.check_output(["systemctl", "is-active", unit_name], text=True).strip() == "inactive",
                "service stop was not confirmed")
        verify_all()
        drain(settings)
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
        recovery_unit = enable_recovery_readonly(expected_unit)
        atomic_write(unit_path, recovery_unit, unit_ref)
        verify_all(check_release=False)
        run_systemctl("daemon-reload")
        run_systemctl("start", unit_name)
        health(health_url, release)
        service_stopped = False
        row = terminal_reads(health_url, marker[0])
        verify_all(check_release=False)
        print(json.dumps({"status": "recovered_routes_active", "release": release,
                          "previous_release": previous_release, "owner": marker[0],
                          "run_id": row["id"], "planned_time": row["planned_time"],
                          "marker_sha256": marker[1][1], "archive_sha256": archive_digest,
                          "release_inputs": commits}, sort_keys=True), flush=True)
    except Exception:
        if switched or unit_changed or service_stopped:
            try:
                current_service_state = subprocess.check_output(["systemctl", "is-active", unit_name], text=True).strip()
                if current_service_state == "active":
                    run_systemctl("stop", unit_name)
                service_stopped = True
                current = app / "current"
                if switched:
                    temp_link = app / "current.rollback"
                    if temp_link.exists() or temp_link.is_symlink():
                        raise RuntimeError("rollback link already exists")
                    os.symlink(baseline["target"], temp_link)
                    os.replace(temp_link, current)
                    switched = False
                if unit_changed:
                    atomic_write(unit_path, baseline["unit"], unit_path.stat())
                    unit_changed = False
                run_systemctl("daemon-reload")
                verify_all(check_release=False)
                run_systemctl("start", unit_name)
                service_stopped = False
                health(health_url, previous_release)
            except Exception as rollback_error:
                print(f"recovery rollback incomplete: {type(rollback_error).__name__}", file=sys.stderr, flush=True)
                raise RuntimeError("recovery failed and rollback could not be proven")
        raise
    finally:
        if pending_link is not None:
            path, expected_id = pending_link
            try:
                if path.is_symlink() and identity(path.lstat()) == expected_id and path.resolve(strict=False) == candidate:
                    path.unlink()
            except OSError:
                pass
        for fd, _ in reversed(held):
            try:
                os.close(fd)
            except OSError:
                pass
        if candidate.exists() and not switched:
            shutil.rmtree(candidate)


def main(argv: list[str]) -> int:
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
