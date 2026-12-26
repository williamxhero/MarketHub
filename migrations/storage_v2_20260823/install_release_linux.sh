#!/usr/bin/env bash
set -Eeuo pipefail
export PIP_DISABLE_PIP_VERSION_CHECK=1
export PIP_PROGRESS_BAR=off

# Recovery is a restricted, no-migration API release cutover.
if [[ ${1-} == --due-owner-recovery ]]; then
  [[ $# == 13 ]] || exit 64
  shift
  recovery_user="$9"
  [[ "$6" =~ ^[a-zA-Z0-9_@][a-zA-Z0-9_.@-]*$ && "$recovery_user" =~ ^[a-z_][a-z0-9_-]*$ ]] || exit 64
  [[ -z "${MARKETHUB_OWNER_STATE_PATH:-}${MARKETHUB_DUE_CAPTURE_PENDING_PATH:-}${MARKETHUB_DATA_UPDATE_ROOT:-}${MARKETHUB_GLOBAL_UPDATE_LOCK_PATH:-}${MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK:-}" ]] || exit 75
  [[ "$(systemctl show --value --property=User "$6.service")" == "$recovery_user" ]] || exit 75
  systemctl is-active --quiet "$6.service" || exit 75
  (( EUID == 0 )) || { echo "recovery cutover requires root" >&2; exit 75; }
  exec /usr/bin/env -i PATH=/usr/bin:/bin /usr/bin/python3 -I -S - "$@" <<'PY'
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

archive, name, app, runtime, env, service, health, digest, user, *commits = sys.argv[1:]
app, runtime, env = map(Path, (app, runtime, env))


def require(condition, message="owner recovery archive or baseline check failed"):
    if not condition:
        print(message, file=sys.stderr)
        raise SystemExit(75)


def identity(st):
    return st.st_dev, st.st_ino, st.st_nlink, st.st_ctime_ns


def baseline():
    current = app / "current"
    dest = current.resolve(strict=True)
    require(current.is_symlink() and dest.parent == app / "releases")
    require(env.resolve(strict=True) == env)
    state = env.lstat()
    require(stat.S_ISREG(state.st_mode) and state.st_nlink == 1 and state.st_size <= 1048576)
    with open(env, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        require(identity(os.fstat(stream.fileno())) == identity(state))
        data = stream.read(1048577)
        require(len(data) == state.st_size and identity(os.fstat(stream.fileno())) == identity(state) == identity(env.lstat()))
    return identity(current.lstat()), dest, identity(dest.stat()), identity(state), hashlib.sha256(data).digest(), data


require(all(path.is_absolute() and path.resolve(strict=True) == path for path in (app, runtime, env)), "non-canonical deployment path")
require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name), "invalid recovery release name")
require(all(re.fullmatch("[0-9a-f]{40}", item) for item in commits), "invalid recovery source pin")
inputs = dict(zip(("market_hub_commit", "quote_mux_commit", "quote_mux_packages_commit"), commits))
before = baseline()
os.umask(0o077)
with tempfile.TemporaryDirectory(prefix="markethub-owner-", dir="/tmp") as directory:
    stage = Path(directory)
    with open(archive, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)) as src, \
            tempfile.TemporaryFile(dir=stage) as snapshot:
        require(stat.S_ISREG(os.fstat(src.fileno()).st_mode))
        measured = hashlib.sha256()
        for block in iter(lambda: src.read(1024 * 1024), b""):
            measured.update(block)
            snapshot.write(block)
        require(measured.hexdigest() == digest, "recovery archive digest mismatch")
        snapshot.seek(0)
        seen = set()
        with tarfile.open(fileobj=snapshot, mode="r:gz") as package:
            for member in package:
                path = PurePosixPath(member.name)
                require(path.parts and path not in seen and ".." not in path.parts, "unsafe recovery archive path")
                require(path.parts[0] in ("MarketHub", "QuoteMux", "QuoteMux_Packages")
                        or (str(path) == "release-inputs.json" and member.isfile()), "unexpected recovery archive root")
                require(member.isdir() or member.isfile(), "linked recovery archive entry")
                seen.add(path)
                target = stage / path
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with package.extractfile(member) as src, target.open("xb") as out:
                        shutil.copyfileobj(src, out)
    bridge = stage / "MarketHub/migrations/storage_v2_20260823/due_owner_recovery.py"
    require(all(p.is_file() for p in (bridge, stage / "QuoteMux/src/quotemux/store/capture.py",
                                      stage / "QuoteMux_Packages/pyproject.toml")))
    require(json.loads((stage / "release-inputs.json").read_bytes()) == inputs, "recovery pins differ from archive")
    require(bridge.is_file(), "recovery bridge missing from archive")
    require(baseline() == before, "deployment baseline changed during recovery staging")
    print(json.dumps(dict(recovery=name, archive_sha256=digest, release_inputs=inputs)), flush=True)
    result = subprocess.run(["/usr/bin/python3", "-I", "-S", "-B", bridge,
                             str(stage), str(app), str(runtime), str(env), health,
                             name, service, user, digest, *commits], cwd=stage,
                            env={"PATH": "/usr/bin:/bin"})
    raise SystemExit(result.returncode if result.returncode >= 0 else 75)
PY
fi

if [[ $# -ne 8 ]]; then
  echo "用法: $0 <archive> <release-name> <app-root> <runtime-root> <env-path> <service-name> <health-url> <archive-sha256>" >&2
  exit 2
fi

archive="$1"
release_name="$2"
app_root="$3"
runtime_root="$4"
env_path="$5"
service_name="$6"
health_url="$7"
archive_sha256="$8"
[[ "$archive_sha256" =~ ^[0-9a-f]{64}$ && "$release_name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || exit 64
unset PYTHONHOME PYTHONUSERBASE PYTHONPATH VIRTUAL_ENV PIP_TARGET PIP_PREFIX PIP_ROOT PIP_USER PIP_PYTHON
unset MARKETHUB_PYTHON MARKETHUB_VENV_ROOT
# Keep caller credentials out of runuser, pip and builds. Never combine the
# caller's password with an admin endpoint supplied by the service file.
declare -A caller_admin=()
for key in MARKETHUB_DB_ADMIN_{HOST,PORT,NAME,USER,PASSWORD}; do
  if [[ -v "$key" ]]; then caller_admin[$key]="${!key}"; fi
  unset "$key"
done
if (( ${#caller_admin[@]} )); then
  caller_admin[MARKETHUB_DB_ADMIN_HOST]="${caller_admin[MARKETHUB_DB_ADMIN_HOST]:-${MARKETHUB_DB_HOST:-127.0.0.1}}"
  caller_admin[MARKETHUB_DB_ADMIN_PORT]="${caller_admin[MARKETHUB_DB_ADMIN_PORT]:-${MARKETHUB_DB_PORT:-5432}}"
fi
[[ "$service_name" =~ ^[a-zA-Z0-9_.@-]+$ && "$service_name" != -* ]] || exit 64
for path in "$app_root" "$runtime_root" "$env_path"; do
  [[ "$path" == /* && "$path" != / && "$path" != *[[:cntrl:]]* ]] || exit 64
done
release_root="$app_root/releases/$release_name"
candidate_root="$app_root/releases/.incoming-${release_name}.$$"
service_user="${MARKETHUB_SERVICE_USER:-}"
if [[ -z "$service_user" ]]; then
  service_user="$(getent passwd 1000 | cut -d: -f1 | head -n1)"
fi
[[ -n "$service_user" ]] || { echo "无法自动确定服务用户，请设置 MARKETHUB_SERVICE_USER" >&2; exit 4; }
postgres_major="${MARKETHUB_POSTGRES_MAJOR:-}"
if [[ -z "$postgres_major" ]]; then
  postgres_major="$(find /usr/share/postgresql -mindepth 3 -maxdepth 3 -path '*/extension/timescaledb.control' -printf '%h\n' 2>/dev/null | awk -F/ '{print $(NF-1)}' | sort -Vr | head -n1)"
fi
[[ -n "$postgres_major" ]] || { echo "没有发现已安装 TimescaleDB 的 PostgreSQL" >&2; exit 5; }
postgres_cluster="${MARKETHUB_POSTGRES_CLUSTER:-main}"
postgres_data="${MARKETHUB_POSTGRES_DATA:-}"
if [[ -z "$postgres_data" ]] && command -v pg_lsclusters >/dev/null 2>&1; then
  postgres_data="$(pg_lsclusters --no-header 2>/dev/null | awk -v major="$postgres_major" -v cluster="$postgres_cluster" '$1 == major && $2 == cluster {print $6; exit}')"
fi
postgres_data="${postgres_data:-$runtime_root/postgresql/$postgres_major/$postgres_cluster}"
package_venv_root="${MARKETHUB_PACKAGE_VENV_ROOT:-$runtime_root/package_venvs/$release_name}"
status_root="$runtime_root/migrations/markethub-storage-v2-20260823"
status_file="$status_root/install-$release_name.status"
release_manifest_path="$status_root/release-$release_name.manifest.json"
previous_current=""
service_stopped=0
current_switched=0
api_switch_started=0
rollback_authorized=0
env_existed=0
unit_path="/etc/systemd/system/$service_name.service"

# systemd resolves WorkingDirectory as the service user. Leave accessible
# paths alone. Grant missing traversal only to that user.
ensure_service_path_traversable() {
  local path="$1"
  while [[ "$path" != "/" && "$path" != "." ]]; do
    [[ -d "$path" ]] || { echo "service path is not a directory: $path" >&2; return 1; }
    if runuser -u "$service_user" -- test -x "$path"; then return 0; fi
    if command -v setfacl >/dev/null 2>&1; then
      setfacl -m "u:${service_user}:x" "$path"
    else
      local owner
      owner="$(stat -c '%U' "$path")"
      if [[ "$owner" == "$service_user" ]]; then
        chmod u+X "$path"
      else
        echo "setfacl is required to grant service traversal: $path" >&2
        return 1
      fi
    fi
    path="$(dirname "$path")"
  done
}

# Do not import admin code from the service-owned checkout, even before pip runs.
# Bind a single private copy to the digest supplied by the Windows caller.
stage_admin_inputs() {
  python3 -I -S - "$archive" "$archive_sha256" "$backup_root" <<'PY'
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tarfile

source, expected, destination = sys.argv[1:]
base = Path(destination)
snapshot = base / "release.tgz"
with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
    if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
        raise SystemExit("release archive must be a regular file")
    with snapshot.open("xb") as output:
        shutil.copyfileobj(src, output)
with snapshot.open("rb") as file:
    digest = sha256()
    for block in iter(lambda: file.read(1024 * 1024), b""):
        digest.update(block)
if digest.hexdigest() != expected:
    raise SystemExit("release archive digest mismatch")

required = {
    "MarketHub/scripts/deploy/api_venv.py",
    "MarketHub/scripts/deploy/bootstrap_database.py",
    "MarketHub/scripts/deploy/dataset-version-vector.sql",
    "MarketHub/scripts/deploy/remove-cache-version-triggers.sql",
    "MarketHub/migrations/storage_v2_20260823/sync_runtime_env.py",
    "MarketHub/requirements.txt",
}
seen = set()
with tarfile.open(snapshot, "r:gz") as package:
    for member in package:
        path = PurePosixPath(member.name)
        if (path.is_absolute() or ".." in path.parts or not (member.isdir() or member.isfile())
                or path in seen or (not path.parts and not member.isdir())):
            raise SystemExit(f"unsafe or duplicate archive member: {member.name}")
        seen.add(path)
        if str(path) in required and member.isfile():
            with package.extractfile(member) as src, (base / path.name).open("xb") as output:
                shutil.copyfileobj(src, output)
            required.remove(str(path))
if required:
    raise SystemExit(f"missing trusted installer inputs: {sorted(required)}")
pins = [s.strip() for s in (base / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if re.match(r"psycopg\b", s.strip(), re.I)]
if len(pins) != 1 or not re.fullmatch(r"psycopg\[binary\]==\d+\.\d+\.\d+", pins[0]):
    raise SystemExit("expected one exact psycopg binary version")
(base / "db-requirement.txt").write_text(pins[0] + "\n", encoding="ascii")
PY
}

write_release_manifest() {
  local source_manifest="$1"
  local archive_hash="$2"
  local file_inventory_hash="$3"
  python3 -I -S - "$source_manifest" "$candidate_manifest_path" "$archive_hash" "$file_inventory_hash" \
    "$archive" "$release_name" "$app_root" "$runtime_root" "$env_path" "$service_name" "$health_url" "$backup_root/release.tgz" <<'PY'
import hashlib
import json
import pathlib
import sys

source_path, output_path, archive_hash, inventory_hash, archive, release_name, app_root, runtime_root, env_path, service_name, health_url, snapshot = sys.argv[1:]
source = json.loads(pathlib.Path(source_path).read_text(encoding="utf-8"))
required = ("migration_id", "package_version", "target_storage_version")
if any(not str(source.get(key, "")) for key in required):
    raise SystemExit("release manifest is missing a version contract")
release_inputs_path = pathlib.Path(source_path).parents[3] / "release-inputs.json"
release_inputs = {}
release_inputs_present = release_inputs_path.is_file()
if release_inputs_present:
    release_inputs = json.loads(release_inputs_path.read_text(encoding="utf-8"))
    if not isinstance(release_inputs, dict):
        raise SystemExit("release-inputs.json must contain an object")
candidate_root = pathlib.Path(source_path).parents[3]
def tree_hash(path):
    if not path.is_dir():
        raise SystemExit(f"release input tree is missing: {path}")
    rows = []
    for item in sorted(path.rglob("*")):
        if item.is_file() and item.name != "release-manifest.json":
            rows.append(f"{item.relative_to(path).as_posix()}\0{hashlib.sha256(item.read_bytes()).hexdigest()}\n".encode())
    return hashlib.sha256(b"".join(rows)).hexdigest()
expected_commit_inputs = {
    "market_hub_tree_sha256": tree_hash(candidate_root / "MarketHub"),
    "quote_mux_tree_sha256": tree_hash(candidate_root / "QuoteMux"),
    "quote_mux_packages_tree_sha256": tree_hash(candidate_root / "QuoteMux_Packages"),
}
if release_inputs_present:
    required_commit_inputs = ("market_hub_commit", "quote_mux_commit", "quote_mux_packages_commit")
    if any(not isinstance(release_inputs.get(key), str) or not release_inputs[key] for key in required_commit_inputs):
        raise SystemExit("release-inputs.json is missing a required commit input")
    if any(len(release_inputs[key]) != 40 or any(char not in "0123456789abcdefABCDEF" for char in release_inputs[key]) for key in required_commit_inputs):
        raise SystemExit("release-inputs.json contains an invalid commit input")
    commit_inputs = {key: release_inputs[key] for key in required_commit_inputs}
else:
    commit_inputs = expected_commit_inputs
actual_archive_hash = hashlib.sha256(pathlib.Path(snapshot).read_bytes()).hexdigest()
if actual_archive_hash != archive_hash:
    raise SystemExit("archive hash changed while writing release manifest")
actual_inventory_hash = tree_hash(candidate_root)
if actual_inventory_hash != inventory_hash:
    raise SystemExit("candidate inventory changed while writing release manifest")
payload = {
    "release_name": release_name,
    "release_version": str(source["package_version"]),
    "target_storage_version": str(source["target_storage_version"]),
    "migration_id": str(source["migration_id"]),
    "archive": archive,
    "archive_sha256": archive_hash,
    "source_manifest_sha256": hashlib.sha256(pathlib.Path(source_path).read_bytes()).hexdigest(),
    "candidate_file_inventory_sha256": inventory_hash,
    "commit_inputs": commit_inputs,
    "tree_inputs": expected_commit_inputs,
    "task_inputs": {
        "app_root": app_root, "runtime_root": runtime_root, "env_path": env_path,
        "service_name": service_name, "health_url": health_url,
    },
    "release_inputs": release_inputs,
}
pathlib.Path(output_path).write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
PY
}

readback_release_manifest() {
  python3 -I -S - "$candidate_manifest_path" "$release_name" <<'PY'
import json
import pathlib
import sys
path = pathlib.Path(sys.argv[1])
payload = json.loads(path.read_text(encoding="utf-8"))
if payload.get("release_name") != sys.argv[2]:
    raise SystemExit("release manifest release name readback mismatch")
for key in ("release_version", "target_storage_version", "migration_id", "archive_sha256", "source_manifest_sha256", "candidate_file_inventory_sha256"):
    if not isinstance(payload.get(key), str) or not payload[key]:
        raise SystemExit(f"release manifest missing {key}")
commit_inputs = payload.get("commit_inputs")
if not isinstance(commit_inputs, dict):
    raise SystemExit("release manifest commit inputs readback is incomplete")
commit_keys = set(commit_inputs)
if commit_keys == {"market_hub_commit", "quote_mux_commit", "quote_mux_packages_commit"}:
    if any(not isinstance(commit_inputs[key], str) or len(commit_inputs[key]) != 40 or any(char not in "0123456789abcdefABCDEF" for char in commit_inputs[key]) for key in commit_keys):
        raise SystemExit("release manifest commit inputs readback is invalid")
elif commit_keys == {"market_hub_tree_sha256", "quote_mux_tree_sha256", "quote_mux_packages_tree_sha256"}:
    if any(not isinstance(commit_inputs[key], str) or not commit_inputs[key] for key in commit_keys):
        raise SystemExit("release manifest tree inputs readback is incomplete")
else:
    raise SystemExit("release manifest commit input schema is incomplete")
inputs = payload.get("task_inputs")
if not isinstance(inputs, dict) or any(not isinstance(inputs.get(key), str) or not inputs[key] for key in ("app_root", "runtime_root", "env_path", "service_name", "health_url")):
    raise SystemExit("release task inputs readback is incomplete")
print(payload["release_version"])
PY
}

inventory_hash() {
  python3 -I -S - "$1" <<'PY'
import hashlib
import pathlib
import sys
root = pathlib.Path(sys.argv[1])
rows = []
for path in sorted(item for item in root.rglob("*") if item.is_file() and item.name != "release-manifest.json"):
    rows.append(f"{path.relative_to(root).as_posix()}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
print(hashlib.sha256(b"".join(rows)).hexdigest())
PY
}

health_readback() {
  local expected_release="${1:-}"
  local payload
  payload="$(curl -fsS --retry 30 --retry-delay 2 --retry-connrefused "$health_url")" || return 1
  printf '%s' "$payload" | python3 -I -S -c '
import json, sys
value = json.load(sys.stdin)
if not isinstance(value, dict) or value.get("status") != "ok":
    raise SystemExit("health response status is not ok")
expected = sys.argv[1]
if expected and str(value.get("version", value.get("release", ""))) != expected:
    raise SystemExit("health release version readback mismatch")
' "$expected_release"
}

check_due_owner() {
  # Only ENOENT means absent. Shell -e also returns false for EACCES/ELOOP.
  python3 -I -S - "$runtime_root" "$app_root" "$env_path" "$package_venv_root" "$global_lock_path" "$maintenance_lock_path" \
    "${owner_paths[@]}" "${MARKETHUB_OWNER_STATE_PATH:-}" \
    "${MARKETHUB_DATA_UPDATE_ROOT:-$runtime_root/data-update}/pending-required-owner" <<'PY'
import os
import sys

runtime, app, env, provider_root, *paths = sys.argv[1:]
locks, owners = paths[:2], list(filter(None, paths[2:]))
def refuse(message):
    print(message, file=sys.stderr)
    raise SystemExit(75)

# A custom provider path must not redirect installation into either API slot.
for resolve in (os.path.abspath, os.path.realpath):
    api = resolve(os.path.join(runtime, ".venv"))
    for root in (provider_root, os.path.join(runtime, "package_venvs")):
        target = resolve(root)
        if (target.startswith(os.path.join(resolve(runtime), ".api-venv."))
                or os.path.commonpath((target, api)) in (target, api)):
            refuse(f"provider path overlaps an API environment: {root}")

# A rollback must never remove the evidence or replace the locked inode.
mutable = [os.path.join(runtime, d) for d in ("scripts", "publisher", ".venv", "package_venvs", "migrations")]
mutable += [os.path.join(app, d) for d in ("current", "current.next", "releases")]
for path in locks + owners + [env]:
    if not os.path.isabs(path) or path.endswith("/"):
        refuse(f"invalid cutover path: {path}")
    for resolve in (os.path.normpath, os.path.realpath):
        value = resolve(path)
        if value.startswith(os.path.join(resolve(runtime), ".api-venv.")):
            refuse(f"cutover path overlaps an API environment: {path}")
        if (path in locks + owners and value in (resolve(env), resolve(env + ".initial-password"))) or any(value == resolve(d) or value.startswith(resolve(d) + "/") for d in mutable):
            refuse(f"cutover path may be replaced during deployment: {path}")
for path in owners:
    try:
        os.lstat(path)
    except FileNotFoundError:
        continue
    except OSError as exc:
        refuse(f"cannot verify owner marker: {exc}")
    refuse(f"active owner marker: {path}")
for lock in map(os.path.realpath, locks):
    for owner in map(os.path.realpath, owners):
        if lock == owner or lock.startswith(owner + "/") or owner.startswith(lock + "/"):
            refuse("cutover lock collides with owner path")
PY
}

load_deployment_env() {
  # The service owns this file. Evaluate it under that account, never as root.
  # Import data for a fixed set of names; no shell text, PATH or loader settings.
  local key present value
  local -a keys=(MARKETHUB_RUNTIME_ROOT MARKETHUB_GLOBAL_UPDATE_LOCK_PATH
    MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK MARKETHUB_OWNER_STATE_PATH MARKETHUB_DATA_UPDATE_ROOT
    MARKETHUB_DB_{,ADMIN_}{HOST,PORT,NAME,USER,PASSWORD})
  {
    for key in "${keys[@]}"; do
      IFS= read -r -d '' present
      IFS= read -r -d '' value
      if [[ "$present" != x ]]; then
        unset "$key"
      elif [[ "$key" == MARKETHUB_DB_ADMIN_* ]]; then
        printf -v "$key" '%s' "$value"
        export -n "$key"
      else
        export "$key=$value"
      fi
    done
  } < <(runuser -u "$service_user" -- /bin/bash --noprofile --norc -euc '
    (( EUID != 0 )) || { echo "service account must not be root" >&2; exit 64; }
    readonly runtime_root="$1" RUNTIME_ROOT="$1" env_path="$2"
    shift 2
    readonly -a keys=("$@")
    set -a
    . "$env_path" >&2
    set +a
    : "${MARKETHUB_RUNTIME_ROOT:?MARKETHUB_RUNTIME_ROOT must be set in the deployment environment}"
    for key in "${keys[@]}"; do printf "%s\0%s\0" "${!key+x}" "${!key-}"; done
  ' _ "$runtime_root" "$env_path" "${keys[@]}")
  wait "$!"
}

# Source in isolation so deployment arguments, PATH and release settings are
# unchanged. The daily wrapper resolves RUNTIME_ROOT before reading this file.
read_cutover_paths() {
  if [[ -e "$env_path" || -L "$env_path" ]]; then
    [[ -f "$env_path" && -r "$env_path" ]] || { echo "unreadable deployment environment" >&2; exit 64; }
    load_deployment_env
  fi
  printf '%s\0' "${MARKETHUB_RUNTIME_ROOT:-$runtime_root}" \
    "${MARKETHUB_GLOBAL_UPDATE_LOCK_PATH:-$runtime_root/locks/global-data-update.lock}" \
    "${MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK:-$runtime_root/audit/stock-bar-maintenance.lock}" \
    "${MARKETHUB_OWNER_STATE_PATH:-}" \
    "${MARKETHUB_DATA_UPDATE_ROOT:-$runtime_root/data-update}/pending-required-owner"
}

verify_cutover_locks() {
  if [[ ! "$global_lock_path" -ef /proc/$$/fd/9 || ! "$maintenance_lock_path" -ef /proc/$$/fd/8 ]]; then
    echo "cutover lock file changed" >&2
    return 75
  fi
  check_due_owner
}

acquire_cutover_locks() {
  local configured_runtime configured_owner configured_required_owner path
  readonly runtime_root env_path RUNTIME_ROOT="$runtime_root"
  [[ ! -L "$env_path" ]] || { echo "refusing symlink deployment environment: $env_path" >&2; exit 64; }
  {
    IFS= read -r -d '' configured_runtime
    IFS= read -r -d '' global_lock_path
    IFS= read -r -d '' maintenance_lock_path
    IFS= read -r -d '' configured_owner
    IFS= read -r -d '' configured_required_owner
  } < <(read_cutover_paths)
  wait "$!"  # A successful read alone does not prove the env loader succeeded.
  readonly global_lock_path maintenance_lock_path
  readonly -a owner_paths=("$runtime_root/data-update/pending-due-owner" "$runtime_root/audit/pending-due-owner"
    "$runtime_root/data-update/pending-required-owner" "$configured_required_owner"
    "${MARKETHUB_OWNER_STATE_PATH:-}" "$configured_owner")
  if [[ "$runtime_root" != /* || "$runtime_root" == */ || "$configured_runtime" != "$runtime_root" ]]; then
    echo "MARKETHUB_RUNTIME_ROOT must match the absolute deployment runtime root" >&2
    exit 64
  fi
  check_due_owner
  if [[ ! -d "$runtime_root" ]]; then install -d -o "$service_user" -g "$service_group" "$runtime_root"; fi
  for path in "$global_lock_path" "$maintenance_lock_path"; do
    if [[ "$path" != /* || "$path" == */ || -L "$path" || "$path" -ef "$env_path" ||
          ( -e "$path" && ! -f "$path" ) ]]; then
      echo "invalid cutover lock path: $path" >&2
      exit 64
    fi
    # Open without truncating either lock.
    # A root-owned first lock would prevent the service user reopening it.
    if [[ ! -d "${path%/*}" && ( "${path%/*}" == "$runtime_root/locks" || "${path%/*}" == "$runtime_root/audit" ) ]]; then
      install -d -o "$service_user" -g "$service_group" "${path%/*}"
    fi
    runuser -u "$service_user" -- bash -c 'mkdir -p -- "$(dirname "$1")" && : >>"$1"' _ "$path"
  done
  exec 9<"$global_lock_path"
  flock -nx 9 || { echo "unable to acquire global update lock" >&2; exit 75; }
  exec 8<"$maintenance_lock_path"
  flock -nx 8 || { echo "unable to acquire stock-bar maintenance writer lock" >&2; exit 75; }
  verify_cutover_locks
}

verify_deployment_env() {
  if [[ "$MARKETHUB_RUNTIME_ROOT" != "$runtime_root" ||
        "${MARKETHUB_GLOBAL_UPDATE_LOCK_PATH:-$runtime_root/locks/global-data-update.lock}" != "$global_lock_path" ||
        "${MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK:-$runtime_root/audit/stock-bar-maintenance.lock}" != "$maintenance_lock_path" ]]; then
    echo "runtime root or lock settings changed during deployment" >&2
    exit 64
  fi
  verify_cutover_locks
}

read_service_state() {
  local state rc=0
  state="$(systemctl is-active "$service_name.service" 2>/dev/null)" || rc=$?
  case "$state:$rc" in
    active:0|inactive:3|inactive:0|failed:3|failed:0) printf '%s\n' "$state" ;;
    *) echo "cannot establish service state: $state (exit $rc)" >&2; return 1 ;;
  esac
}

# Never redirect privileged output through a pre-existing file in the service's
# writable migration directory. The private gate is the rollback authority.
publish_receipt() {
  [[ ! -L "$2" ]] || { echo "refusing symlink receipt: $2" >&2; return 1; }
  cp -T --remove-destination -- "$1" "$2"
}

record_status() {
  printf '%s\n' "$1" >"$backup_root/status"
  publish_receipt "$backup_root/status" "$status_file"
}

file_identity() {
  stat -c '%d:%i:%s:%y' -- "$1"
}

remove_created_file() {
  local path="$1" identity="$2"
  if [[ -n "$identity" && "$(file_identity "$path" 2>/dev/null || true)" == "$identity" ]]; then
    rm -f -- "$path"
  fi
}

capture_owner_quiescence_gate() {
  local state
  state="$(read_service_state)" || return 1
  if [[ -n "${cutover_state:-}" && "$state" != "$cutover_state" ]]; then
    echo "service changed during cutover: $cutover_state -> $state" >&2
    return 1
  fi
  cutover_state="$state"
  verify_cutover_locks || return 1
  if [[ "$state" != "active" ]]; then
    [[ "$state" == "inactive" && -z "$previous_current" ]] || {
      echo "unable to establish service state before cutover: $state" >&2
      return 1
    }
    printf '{"service_state":"%s","capture_state":"inactive","owner_state":"inactive","quiescent":true}\n' "$state" >"$backup_root/gate.json"
    publish_receipt "$backup_root/gate.json" "$status_root/safety-gate-$release_name.json"
    return 0
  fi
  local api_base running
  api_base="${health_url%/api/health}"
  health_readback "" || { echo "active service health cannot be read before cutover" >&2; return 1; }
  running="$(curl -fsS --max-time 10 "$api_base/api/admin/capture-runs?status=running&limit=500")" || {
    echo "active capture state cannot be read before cutover" >&2
    return 1
  }
  RUNNING_PAYLOAD="$running" python3 -I -S - <<'PY'
import json
import os
value = json.loads(os.environ["RUNNING_PAYLOAD"])
if not isinstance(value, list):
    raise SystemExit("capture-runs response is not a list")
if value:
    raise SystemExit("active captures are still running")
PY
  verify_cutover_locks || return 1
  printf '{"service_state":"active","capture_state":"empty","owner_state":"empty","quiescent":true}\n' >"$backup_root/gate.json"
  publish_receipt "$backup_root/gate.json" "$status_root/safety-gate-$release_name.json"
}

verify_saved_gate() {
  python3 -I -S - "$backup_root/gate.json" <<'PY'
import json
import pathlib
import sys
value = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
if value.get("quiescent") is not True or value.get("capture_state") not in {"empty", "inactive"}:
    raise SystemExit("saved safety gate is not quiescent")
PY
}

rollback_quiescence_gate() {
  local state
  state="$(read_service_state)" || return 1
  [[ "$state" == "inactive" || "$state" == "failed" ]] || {
    echo "service is not stopped for rollback: $state" >&2
    return 1
  }
  verify_cutover_locks
}

[[ "$(id -u)" -eq 0 ]] || { echo "本脚本必须由 root 执行" >&2; exit 3; }
test -f "$archive"
[[ "$(id -u "$service_user")" =~ ^[1-9][0-9]*$ ]] || { echo "service account must be unprivileged" >&2; exit 64; }
service_group="$(id -gn "$service_user")"
test -x "/usr/lib/postgresql/$postgres_major/bin/initdb"
test -f "/usr/share/postgresql/$postgres_major/extension/timescaledb.control"
acquire_cutover_locks
backup_root="$(mktemp -d /tmp/markethub-install.XXXXXXXXXX)"
readonly backup_root
trap 'rm -rf -- "$backup_root"' EXIT
stage_admin_inputs
candidate_manifest_path="$backup_root/release-manifest.json"
readonly candidate_manifest_path
# The parent holds both locks through EXIT rollback. Do not pass either
# descriptor to installers, services or their descendants.
(
env_backup="$backup_root/env"
unit_backup="$backup_root/unit"
created_env=""
created_unit=""
created_current=""
created_candidate=""
cutover_state=""
for target in "$env_path" "$unit_path" "$runtime_root/migrations" "$status_root" "$status_file"; do
  [[ ! -L "$target" ]] || { echo "refusing symlink installation target: $target" >&2; exit 64; }
done
mkdir -p "$status_root"
record_status running
if [[ -e "$app_root/current" || -L "$app_root/current" ]]; then
  [[ -L "$app_root/current" && -d "$app_root/current" ]] || { echo "invalid existing current pointer" >&2; exit 64; }
  previous_current="$(readlink -e "$app_root/current")"
fi
if [[ -e "$release_root" || -L "$release_root" ]]; then
  echo "refusing to replace an existing release: $release_root" >&2
  exit 6
fi
if [[ -f "$env_path" ]]; then
  env_existed=1
  cp -p -- "$env_path" "$env_backup"
fi
if [[ -f "$unit_path" ]]; then
  cp -p -- "$unit_path" "$unit_backup"
fi

finish() {
  local exit_code="$?"
  trap - EXIT
  if [[ "$exit_code" -ne 0 ]]; then
    # A failed health check can leave the new service running. Keep its
    # pointer, environment and unit together until rollback is proven safe.
    if [[ "$api_switch_started" -eq 1 || "$current_switched" -eq 1 ]] && ! rollback_quiescence_gate; then
      echo "rollback safety not established; preserving current, environment and unit for inspection" >&2
      record_status "failed:$exit_code"
      return
    fi
    if [[ "$api_switch_started" -eq 1 ]]; then
      if ! python3 -I -S "$backup_root/api_venv.py" restore "$runtime_root" "$api_venv"; then
        echo "API environment rollback failed; refusing to restart MarketHub" >&2
        record_status "failed:$exit_code"
        return
      fi
    fi
    # A failed candidate never deletes the old release.  Restore the old
    # pointer/config only when this invocation actually switched it; if the
    # safety gate was not proven, leave the service stopped for operator review.
    if [[ "$current_switched" -eq 1 && -n "$previous_current" ]]; then
      ln -sfn -- "$previous_current" "$app_root/current.next"
      mv -Tf -- "$app_root/current.next" "$app_root/current"
      current_switched=0
    fi
    if [[ -z "$previous_current" ]]; then
      remove_created_file "$app_root/current" "$created_current"
    fi
    if [[ "$env_existed" -eq 1 && -f "$env_backup" ]]; then
      cp -pT --remove-destination -- "$env_backup" "$env_path"
    else
      remove_created_file "$env_path" "$created_env"
    fi
    if [[ -f "$unit_backup" ]]; then
      cp -pT --remove-destination -- "$unit_backup" "$unit_path"
    else
      remove_created_file "$unit_path" "$created_unit"
    fi
    if [[ "$service_stopped" -eq 1 && "$rollback_authorized" -eq 1 ]]; then
      systemctl daemon-reload >/dev/null 2>&1 || true
      if rollback_quiescence_gate; then
        systemctl start "$service_name.service" >/dev/null 2>&1 || true
        health_readback "$(basename "$previous_current")" >/dev/null 2>&1 || true
      else
        echo "saved safety gate could not be revalidated; service remains stopped" >&2
      fi
    else
      echo "service remains stopped because rollback safety was not proven" >&2
    fi
    if [[ -n "$candidate_root" && -n "$created_candidate" && "$(stat -c '%d:%i' -- "$candidate_root" 2>/dev/null || true)" == "$created_candidate" ]]; then
      rm -rf -- "$candidate_root"
    fi
  fi
  if [[ "$exit_code" -eq 0 ]]; then
    record_status success
  else
    record_status "failed:$exit_code"
  fi
}
trap finish EXIT

if [[ ! -f "$postgres_data/PG_VERSION" ]]; then
  install -d -o postgres -g postgres -m 0700 "$postgres_data"
  runuser -u postgres -- "/usr/lib/postgresql/$postgres_major/bin/initdb" \
    -D "$postgres_data" --auth-local=peer --auth-host=scram-sha-256
fi

pg_ctlcluster "$postgres_major" "$postgres_cluster" start || {
  journalctl -u "postgresql@$postgres_major-$postgres_cluster.service" -n 100 --no-pager >&2 || true
  exit 10
}

install -d -o "$service_user" -g "$service_group" "$app_root/releases" "$runtime_root" "$(dirname "$env_path")"
ensure_service_path_traversable "$app_root/releases"
runuser -u "$service_user" -- mkdir -- "$candidate_root"
created_candidate="$(stat -c '%d:%i' -- "$candidate_root")"
runuser -u "$service_user" -- tar --no-same-owner -xzf - -C "$candidate_root" <"$backup_root/release.tgz"
test -f "$candidate_root/MarketHub/migrations/storage_v2_20260823/manifest.json"
runuser -u "$service_user" -- find "$candidate_root/MarketHub" -type f -name '*.sh' -exec chmod 0755 {} +
ensure_service_path_traversable "$candidate_root/MarketHub/services/markethub_api"
archive_hash="$archive_sha256"
candidate_inventory_hash="$(inventory_hash "$candidate_root")"
write_release_manifest "$candidate_root/MarketHub/migrations/storage_v2_20260823/manifest.json" "$archive_hash" "$candidate_inventory_hash"
release_version="$(readback_release_manifest)"
runuser -u "$service_user" -- tee "$candidate_root/release-manifest.json" <"$candidate_manifest_path" >/dev/null
mkdir -p "$status_root"
publish_receipt "$candidate_manifest_path" "$release_manifest_path"

initial_password_id=""
if [[ ! -f "$env_path" ]]; then
  # Creating a PostgreSQL login commits before application setup can fail.
  # Rollback removes the release-specific env, so preserve the original
  # credential privately across retries instead of resetting an existing role.
  db_password="$(python3 -I -S - "$env_path.initial-password" <<'PY'
import os
import re
import secrets
import stat
import sys

path = sys.argv[1]
try:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except FileExistsError:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise SystemExit("unsafe initial password file")
        password = file.read(49).decode("ascii")
        if not re.fullmatch("[0-9a-f]{48}", password):
            raise SystemExit("invalid initial password file")
else:
    password = secrets.token_hex(24)
    with os.fdopen(fd, "w", encoding="ascii") as file:
        file.write(password)
        file.flush()
        os.fsync(fd)
print(password)
PY
)"
  initial_password_id="$(file_identity "$env_path.initial-password")"
  (umask 077; set -o noclobber; cat >"$env_path") <<ENV
MARKETHUB_HOST=127.0.0.1
MARKETHUB_PORT=8803
MARKETHUB_DB_HOST=127.0.0.1
MARKETHUB_DB_PORT=5432
MARKETHUB_DB_NAME=markethub
MARKETHUB_DB_USER=markethub
MARKETHUB_DB_PASSWORD=$db_password
MARKETHUB_RUNTIME_ROOT=$runtime_root
MARKETHUB_DATA_ROOT=$runtime_root/store
MARKETHUB_LOG_ROOT=$runtime_root/logs
MARKETHUB_DATA_UPDATE_ROOT=$runtime_root/data-update
MARKETHUB_EXPORT_ROOT=$app_root/exports
QUOTEMUX_RUNTIME_ROOT=$runtime_root/runtime
QUOTEMUX_CACHE_PAYLOAD_ROOT=$runtime_root/cache_payloads
QUOTEMUX_PACKAGE_REPO_SPEC=$candidate_root/QuoteMux_Packages
QUOTEMUX_PACKAGE_VENV_ROOT=$package_venv_root
QUOTEMUX_ALLOW_LOCAL_PACKAGE_REPO=true
ENV
  created_env="$(file_identity "$env_path")"
elif [[ "$env_existed" -eq 0 || -L "$env_path" ]]; then
  echo "environment appeared or changed before installation" >&2
  exit 64
fi

# Existing deployments keep database credentials and site-specific settings,
# but every release-scoped path must move atomically to the release being
# installed.  Otherwise maintenance processes that source this file can
# recreate a retired provider environment even when the systemd unit is new.
python3 -I -S "$backup_root/sync_runtime_env.py" \
  --env-file "$env_path" \
  --app-root "$app_root" \
  --runtime-root "$runtime_root" \
  --release-root "$candidate_root" \
  --package-venv-root "$package_venv_root"
if [[ -n "$created_env" ]]; then created_env="$(file_identity "$env_path")"; fi
chmod 0600 "$env_path"
chown "$service_user:$service_group" "$env_path"

load_deployment_env
verify_deployment_env
# Require two consistent live snapshots, including the first-install inactive case.
capture_owner_quiescence_gate
capture_owner_quiescence_gate
rollback_authorized=1
if [[ "$cutover_state" == "active" ]]; then
  systemctl stop "$service_name.service" >/dev/null 2>&1 || { echo "service stop failed; old release remains current" >&2; exit 11; }
  service_stopped=1
  [[ "$(read_service_state)" == inactive ]] || { echo "service stop not confirmed" >&2; exit 11; }
fi
verify_cutover_locks

mv -T -- "$candidate_root" "$release_root"
candidate_root=""
release_root="$app_root/releases/$release_name"
ensure_service_path_traversable "$release_root/MarketHub/services/markethub_api"
python3 -I -S "$backup_root/sync_runtime_env.py" \
  --env-file "$env_path" \
  --app-root "$app_root" \
  --runtime-root "$runtime_root" \
  --release-root "$release_root" \
  --package-venv-root "$package_venv_root"
if [[ -n "$created_env" ]]; then created_env="$(file_identity "$env_path")"; fi
chmod 0600 "$env_path"
chown "$service_user:$service_group" "$env_path"

# Build only the pinned database client in the private admin environment.
# Never import application packages or service-provided .pth files as root.
python3 -I -m venv "$backup_root/db-venv"
admin_python="$backup_root/db-venv/bin/python"
"$admin_python" -I -m pip install --only-binary=:all: -r "$backup_root/db-requirement.txt"
"$admin_python" -I -m pip check

# Keep the active interpreter untouched, including its editable QuoteMux path.
api_venv="$(python3 -I -S "$backup_root/api_venv.py" prepare "$runtime_root")"
readonly api_venv
chown -h "$service_user:$service_group" "$api_venv"
ensure_service_path_traversable "$api_venv"
as_service() {
  runuser -u "$service_user" -- env \
    MARKETHUB_PYTHON="$api_venv/bin/python" MARKETHUB_VENV_ROOT="$api_venv" VIRTUAL_ENV="$api_venv" \
    MARKETHUB_RUNTIME_ROOT="$runtime_root" MARKETHUB_ENV_PATH="$env_path" \
    QUOTEMUX_PACKAGE_REPO_SPEC="$release_root/QuoteMux_Packages" \
    QUOTEMUX_PACKAGE_VENV_ROOT="$package_venv_root" QUOTEMUX_ALLOW_LOCAL_PACKAGE_REPO=true \
    QUOTEMUX_RUNTIME_ROOT="$runtime_root/runtime" \
    PYTHONPATH="$release_root/MarketHub/services/markethub_api:$release_root/QuoteMux/src:$release_root/MarketHub/services/markethub_api/src" \
    "$@"
}
as_service python3 -I -m venv "$api_venv"
api_python="$api_venv/bin/python"
as_service "$api_python" -I -m pip install --upgrade pip
as_service "$api_python" -I -m pip install -e "$release_root/QuoteMux"
as_service "$api_python" -I -m pip install -r "$release_root/MarketHub/requirements.txt"
as_service "$api_python" -I -m pip check
load_deployment_env
verify_deployment_env
install -d -o "$service_user" -g "$service_group" \
  "$runtime_root"/{runtime,cache_payloads,package_venvs,store,logs,data-update,migrations,scripts} \
  "$package_venv_root" "$app_root/exports"
as_service "$api_python" "$release_root/MarketHub/scripts/deploy/install_all_packages.py"
as_service "$api_python" -I -m pip check
verify_saved_gate
verify_cutover_locks
[[ "$(read_service_state)" == inactive ]] || { echo "service no longer stopped before bootstrap" >&2; exit 11; }
bootstrap_admin() (
  if (( ${#caller_admin[@]} )); then
    unset MARKETHUB_DB_ADMIN_{HOST,PORT,NAME,USER,PASSWORD}
    for key in "${!caller_admin[@]}"; do export "$key=${caller_admin[$key]}"; done
  fi
  export MARKETHUB_DB_ADMIN_{HOST,PORT,NAME,USER,PASSWORD}
  exec "$admin_python" -I "$backup_root/bootstrap_database.py" --phase "$1"
)
bootstrap_admin prepare
as_service "$api_python" "$release_root/MarketHub/scripts/deploy/bootstrap_database.py" --phase application
bootstrap_admin finalize

verify_saved_gate
verify_cutover_locks
[[ "$(read_service_state)" == inactive ]] || { echo "service no longer stopped before current switch" >&2; exit 11; }
api_switch_started=1
python3 -I -S "$backup_root/api_venv.py" activate "$runtime_root" "$api_venv"
python3 -I -S "$backup_root/api_venv.py" verify "$runtime_root" "$api_venv"
verify_cutover_locks
[[ "$(read_service_state)" == inactive ]] || { echo "service no longer stopped after API switch" >&2; exit 11; }
ln -sT "$release_root" "$app_root/current.next"
mv -Tf "$app_root/current.next" "$app_root/current"
current_switched=1
if [[ -z "$previous_current" ]]; then created_current="$(file_identity "$app_root/current")"; fi

cat >"$backup_root/new-unit" <<UNIT
[Unit]
Description=MarketHub API
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=simple
User=$service_user
Group=$service_group
WorkingDirectory=$app_root/current/MarketHub/services/markethub_api
EnvironmentFile=$env_path
Environment=MARKETHUB_RELEASE=$release_name
Environment=PYTHONPATH=$app_root/current/MarketHub/services/markethub_api:$app_root/current/QuoteMux/src:$app_root/current/MarketHub/services/markethub_api/src
Environment=QUOTEMUX_PACKAGE_REPO_SPEC=$app_root/current/QuoteMux_Packages
Environment=QUOTEMUX_PACKAGE_VENV_ROOT=$package_venv_root
ExecStart=$runtime_root/.venv/bin/python $app_root/current/MarketHub/services/markethub_api/app.py
Restart=always
RestartSec=5
KillSignal=SIGTERM
# Let Uvicorn drain active requests and their background capture tasks before
# systemd considers the API service stopped.
KillMode=mixed
TimeoutStopSec=infinity
MemoryHigh=12G
MemoryMax=18G
MemorySwapMax=2G
OOMPolicy=stop

[Install]
WantedBy=multi-user.target
UNIT
if [[ ! -f "$unit_backup" ]]; then
  (set -o noclobber; cat "$backup_root/new-unit" >"$unit_path")
  created_unit="$(file_identity "$unit_path")"
else
  chmod --reference="$unit_backup" "$backup_root/new-unit"
  cp -pT --remove-destination -- "$backup_root/new-unit" "$unit_path"
fi
systemctl daemon-reload
if [[ -n "$previous_current" ]]; then systemctl enable "$service_name.service"; fi

evidence_root="$runtime_root/migrations/markethub-storage-v2-20260823"
install -d -o "$service_user" -g "$service_group" "$evidence_root"
as_service "$api_python" "$release_root/MarketHub/migrations/storage_v2_20260823/release_migration.py" \
  --env-file "$env_path" --output "$evidence_root/apply.json" \
  apply --writers-paused
as_service "$api_python" "$release_root/MarketHub/migrations/storage_v2_20260823/release_migration.py" \
  --env-file "$env_path" --output "$evidence_root/verify.json" verify

python3 -I -S "$backup_root/api_venv.py" verify "$runtime_root" "$api_venv"
verify_saved_gate
verify_cutover_locks
[[ "$(read_service_state)" == inactive ]] || { echo "service state changed before start" >&2; exit 11; }
systemctl start "$service_name.service"
health_readback "$release_name"
if [[ -z "$previous_current" ]]; then systemctl enable "$service_name.service"; fi
remove_created_file "$env_path.initial-password" "$initial_password_id"
# The caller owns the upload path. Only the private snapshot is ours to remove.
echo "本机发布与迁移完成: $release_name"
) 8>&- 9>&-
