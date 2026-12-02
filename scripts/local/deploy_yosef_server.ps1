[CmdletBinding(DefaultParameterSetName = "Deploy")]
param(
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy")][string]$HostName,
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy")][string]$RemoteRoot,
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy")][string]$RemoteRuntimeRoot,
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy")][string]$RemoteEnvPath,
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy")][string]$ServiceName,
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy")][string]$HealthUrl,
    [Parameter(ParameterSetName = "Deploy")][string]$ServiceUser = "",
    [string]$QuoteMuxSourceRoot = "",
    [string]$QuoteMuxPackagesSourceRoot = "",
    [Parameter(ParameterSetName = "Deploy")][ValidateSet("peer", "env")][string]$PrivilegedMigrationMode = "peer",
    [Parameter(ParameterSetName = "Deploy")][string]$PrivilegedMigrationEnvPath = "/data/markethub/env/quotemux-futures-partial-migration.env",
    [Parameter(ParameterSetName = "Deploy")][string]$ReusePackageVenvRoot = "",
    [Parameter(ParameterSetName = "Deploy")][ValidateRange(30, 1800)][int]$CaptureDrainTimeoutSeconds = 300,
    [Parameter(ParameterSetName = "Deploy")][ValidateRange(1, 60)][int]$CaptureDrainRetrySeconds = 10,
    [Parameter(ParameterSetName = "Deploy")][switch]$AllowCaptureDrainServiceStop,
    [Parameter(ParameterSetName = "Deploy")][string]$StockCatalogAuthorityBundle = "",
    [Parameter(ParameterSetName = "Deploy")][string]$StockCatalogRunKey = "",
    [Parameter(ParameterSetName = "Deploy")][string[]]$StockCatalogKnownDirtyDataVersion = @(),
    [Parameter(Mandatory = $true, ParameterSetName = "PrepareArchive")][string]$PrepareReleaseArchivePath,
    [Parameter(ParameterSetName = "Deploy")][string]$ReleaseArchivePath = "",
    [Parameter(ParameterSetName = "Deploy")][string]$ExpectedReleaseArchiveSha256 = ""
)

$ErrorActionPreference = "Stop"

if ($ReleaseArchivePath -and $ExpectedReleaseArchiveSha256 -notmatch '^[0-9a-fA-F]{64}$') {
    throw "ReleaseArchivePath requires ExpectedReleaseArchiveSha256 (64 hexadecimal characters)"
}
if ($ExpectedReleaseArchiveSha256 -and -not $ReleaseArchivePath) {
    throw "ExpectedReleaseArchiveSha256 requires ReleaseArchivePath"
}

function Invoke-NativeCommand {
    param([Parameter(Mandatory = $true)][string]$FilePath, [Parameter(Mandatory = $true)][string[]]$Arguments)

    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "命令执行失败: $FilePath $($Arguments -join ' ')"
    }
}

function Get-PinnedCommit {
    param([Parameter(Mandatory = $true)][string]$RepositoryPath)

    $trackedChanges = @((& git -C $RepositoryPath status --porcelain=v1) | Where-Object { $_ -notmatch '^\?\?' })
    if ($trackedChanges.Count -ne 0) {
        throw "部署输入仓库不能有已跟踪的未提交改动: $RepositoryPath"
    }
    $commit = ((& git -C $RepositoryPath rev-parse HEAD) -replace "`0", "").Trim()
    if ($LASTEXITCODE -ne 0 -or $commit -notmatch '^[0-9a-f]{40}$') {
        throw "无法固定部署输入 commit: $RepositoryPath"
    }
    return $commit
}

$marketHubRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$workspaceRoot = Split-Path $marketHubRoot -Parent
$quoteMuxRoot = if ([string]::IsNullOrWhiteSpace($QuoteMuxSourceRoot)) { Join-Path $workspaceRoot "QuoteMux" } else { $QuoteMuxSourceRoot }
$quoteMuxPackagesRoot = if ([string]::IsNullOrWhiteSpace($QuoteMuxPackagesSourceRoot)) { Join-Path $workspaceRoot "QuoteMux_Packages" } else { $QuoteMuxPackagesSourceRoot }
$quoteMuxRoot = (Resolve-Path -LiteralPath $quoteMuxRoot).Path
$quoteMuxPackagesRoot = (Resolve-Path -LiteralPath $quoteMuxPackagesRoot).Path
foreach ($path in @($marketHubRoot, $quoteMuxRoot, $quoteMuxPackagesRoot)) {
    if (-not (Test-Path -LiteralPath $path -PathType Container)) {
        throw "缺少部署目录: $path"
    }
}
$stockCatalogBundlePath = ""
if (-not [string]::IsNullOrWhiteSpace($StockCatalogAuthorityBundle)) {
    $stockCatalogBundlePath = (Resolve-Path -LiteralPath $StockCatalogAuthorityBundle).Path
    if (-not (Test-Path -LiteralPath $stockCatalogBundlePath -PathType Leaf)) {
        throw "Stock catalog authority bundle does not exist: $stockCatalogBundlePath"
    }
    if ([string]::IsNullOrWhiteSpace($StockCatalogRunKey)) {
        throw "StockCatalogRunKey is required with StockCatalogAuthorityBundle"
    }
    if ($StockCatalogRunKey -notmatch '^[A-Za-z0-9._:-]+$') {
        throw "StockCatalogRunKey contains unsupported characters"
    }
    foreach ($version in $StockCatalogKnownDirtyDataVersion) {
        if ($version -notmatch '^mhf-v1-[0-9a-f]{64}$') {
            throw "Invalid stock catalog dirty data_version: $version"
        }
    }
}
$releaseName = "deploy_$(Get-Date -Format 'yyyyMMdd_HHmmss')_$([guid]::NewGuid().ToString('N'))"
$marketHubCommit = Get-PinnedCommit $marketHubRoot
$quoteMuxCommit = Get-PinnedCommit $quoteMuxRoot
$quoteMuxPackagesCommit = Get-PinnedCommit $quoteMuxPackagesRoot
$tempRoot = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath()).TrimEnd('\', '/')
$stagingName = "$releaseName-source"
$stagingRoot = Join-Path $tempRoot $stagingName
$archivePath = Join-Path $stagingRoot "$releaseName.tgz"
$remoteArchive = "/tmp/$releaseName.tgz"
$remoteStockCatalogBundle = ""
$stockCatalogBundleSha256 = ""
New-Item -ItemType Directory -Path $stagingRoot -ErrorAction Stop | Out-Null
try {
    foreach ($source in @(
        @{ Path = $marketHubRoot; Commit = $marketHubCommit; Name = "MarketHub" },
        @{ Path = $quoteMuxRoot; Commit = $quoteMuxCommit; Name = "QuoteMux" },
        @{ Path = $quoteMuxPackagesRoot; Commit = $quoteMuxPackagesCommit; Name = "QuoteMux_Packages" }
    )) {
        $sourceArchive = Join-Path $stagingRoot ("$($source.Name).tar")
        Invoke-NativeCommand -FilePath "git" -Arguments @("-C", $source.Path, "archive", "--format=tar", "--prefix=$($source.Name)/", "--output=$sourceArchive", $source.Commit)
        Invoke-NativeCommand -FilePath "tar.exe" -Arguments @("-xf", $sourceArchive, "-C", $stagingRoot)
        Microsoft.PowerShell.Management\Remove-Item -LiteralPath $sourceArchive -Force
    }
    Invoke-NativeCommand -FilePath "tar.exe" -Arguments @(
        "-czf", $archivePath,
        "--exclude=.git", "--exclude=.pytest_cache", "--exclude=__pycache__",
        "--exclude=.venv", "--exclude=build", "--exclude=*.egg-info", "--exclude=quotemux_packages.egg-info",
        "--exclude=runtime", "--exclude=.runtime", "--exclude=.tmp", "--exclude=scratch", "--exclude=tests",
        "-C", $stagingRoot, "MarketHub", "QuoteMux", "QuoteMux_Packages"
    )
    $archiveSha256 = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($PSCmdlet.ParameterSetName -eq "PrepareArchive") {
        $destination = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($PrepareReleaseArchivePath)
        [IO.File]::Copy($archivePath, $destination)
        [ordered]@{
            archive_path = $destination
            archive_sha256 = $archiveSha256
            release_inputs = [ordered]@{
                market_hub_commit = $marketHubCommit
                quote_mux_commit = $quoteMuxCommit
                quote_mux_packages_commit = $quoteMuxPackagesCommit
            }
        } | ConvertTo-Json -Depth 3
        return
    }
    if ($ReleaseArchivePath -or $stockCatalogBundlePath) {
        $localPython = (Get-Command python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    }
    if ($ReleaseArchivePath) {
        $preparedArchive = Join-Path $stagingRoot "prepared-release.tgz"
        Copy-Item -LiteralPath $ReleaseArchivePath -Destination $preparedArchive
        $preparedSha256 = (Get-FileHash -LiteralPath $preparedArchive -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($preparedSha256 -cne $ExpectedReleaseArchiveSha256.ToLowerInvariant()) {
            throw "Prepared release archive SHA-256 does not match ExpectedReleaseArchiveSha256"
        }
        Invoke-NativeCommand -FilePath $localPython -Arguments @(
            "-I", "-B", (Join-Path $stagingRoot "MarketHub/scripts/local/verify_release_archive.py"),
            $archivePath, $preparedArchive
        )
        $archivePath = $preparedArchive
        $archiveSha256 = $preparedSha256
    }
    if ($stockCatalogBundlePath) {
        $stagedAuthorityBundle = Join-Path $stagingRoot "stock-catalog-authority.json"
        Copy-Item -LiteralPath $stockCatalogBundlePath -Destination $stagedAuthorityBundle
        $stockCatalogBundleSha256 = (Get-FileHash -LiteralPath $stagedAuthorityBundle -Algorithm SHA256).Hash.ToLowerInvariant()
        $gateMember = "MarketHub/migrations/stock_catalog_recovery_v1_20260910/release_migration.py"
        Invoke-NativeCommand -FilePath "tar.exe" -Arguments @("-xf", $archivePath, "-C", $stagingRoot, $gateMember)
        Invoke-NativeCommand -FilePath $localPython -Arguments @(
            "-I", "-B", (Join-Path $stagingRoot $gateMember), "check-release-inputs",
            "--bundle", $stagedAuthorityBundle,
            "--expected-market-hub-commit", $marketHubCommit,
            "--expected-quote-mux-commit", $quoteMuxCommit,
            "--expected-quote-mux-packages-commit", $quoteMuxPackagesCommit
        )
        $remoteStockCatalogBundle = "/tmp/$releaseName-stock-catalog-authority.json"
    }
    if ([string]::IsNullOrWhiteSpace($ServiceUser)) {
        $ServiceUser = (& ssh $HostName "id -un") -replace "`0", ""
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($ServiceUser)) {
            throw "无法确定远端 MarketHub 服务用户"
        }
        $ServiceUser = $ServiceUser.Trim()
    }
    Invoke-NativeCommand -FilePath "scp" -Arguments @($archivePath, ($HostName + ':' + $remoteArchive))
    if ($remoteStockCatalogBundle) {
        Invoke-NativeCommand -FilePath "scp" -Arguments @($stagedAuthorityBundle, ($HostName + ':' + $remoteStockCatalogBundle))
    }
}
finally {
    if (Test-Path -LiteralPath $stagingRoot) {
        $resolvedStage = (Resolve-Path -LiteralPath $stagingRoot).Path
        if ((Split-Path -Parent $resolvedStage) -eq $tempRoot -and (Split-Path -Leaf $resolvedStage) -ceq $stagingName) {
            Microsoft.PowerShell.Management\Remove-Item -LiteralPath $resolvedStage -Recurse -Force
        }
    }
}

$stockCatalogDirtyJson = ConvertTo-Json -Compress -InputObject @($StockCatalogKnownDirtyDataVersion)
$stockCatalogDirtyBase64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($stockCatalogDirtyJson))

$remoteScript = @'
set -euo pipefail
remote_root="$1"
release_name="$2"
remote_archive="$3"
runtime_root="$4"
env_path="$5"
service_name="$6"
service_user="$7"
health_url="$8"
market_hub_commit="$9"
quote_mux_commit="${10}"
quote_mux_packages_commit="${11}"
migration_mode="${12}"
migration_env_path="${13}"
capture_drain_timeout_seconds="${14}"
capture_drain_retry_seconds="${15}"
allow_capture_drain_service_stop="${16}"
reuse_package_venv_root="${17}"
stock_catalog_bundle="${18}"
stock_catalog_run_key="${19}"
stock_catalog_dirty_base64="${20}"
archive_sha256="${21}"
stock_catalog_bundle_sha256="${22}"
verify_uploaded_file() {
  local expected="$1" path="$2" actual
  if [[ ! "$expected" =~ ^[0-9a-f]{64}$ ]] ||
     ! actual="$(sha256sum < "$path")" ||
     [ "${actual%% *}" != "$expected" ]; then
    echo "deployment input SHA-256 verification failed: $path" >&2
    return 65
  fi
}
verify_uploaded_file "$archive_sha256" "$remote_archive"
if [ -n "$stock_catalog_bundle" ]; then
  verify_uploaded_file "$stock_catalog_bundle_sha256" "$stock_catalog_bundle"
  # Validate the exact packaged inputs before backups, dependency installation or schema changes.
  tar -xOzf "$remote_archive" MarketHub/migrations/stock_catalog_recovery_v1_20260910/release_migration.py |
    python3 -I -B - check-release-inputs \
      --bundle "$stock_catalog_bundle" \
      --expected-market-hub-commit "$market_hub_commit" \
      --expected-quote-mux-commit "$quote_mux_commit" \
      --expected-quote-mux-packages-commit "$quote_mux_packages_commit"
fi
reader_env_path="$(dirname "$env_path")/quotemux-public-reader.env"
publisher_env_path="$(dirname "$env_path")/quotemux-futures-partial-publisher.env"
release_root="$remote_root/releases/$release_name"
release_venv="$runtime_root/release_venvs/$release_name"
release_python="$release_venv/bin/python"
package_venv_root="$runtime_root/package_venvs/$release_name"
if [ -n "$reuse_package_venv_root" ]; then
  if ! test -d "$reuse_package_venv_root"; then
    echo "requested reusable package venv root does not exist: $reuse_package_venv_root" >&2
    exit 64
  fi
  active_package_venv_root="$(
    . "$env_path"
    realpath -m -- "${QUOTEMUX_PACKAGE_VENV_ROOT:-${QUOTEMUX_RUNTIME_ROOT:-$runtime_root/runtime}/package_venvs}"
  )"
  reusable_root="$(realpath -e -- "$reuse_package_venv_root")"
  if [[ "$reusable_root" = / || "$active_package_venv_root" = / ||
        "$reusable_root" = "$active_package_venv_root" ||
        "$reusable_root" = "$active_package_venv_root/"* ||
        "$active_package_venv_root" = "$reusable_root/"* ]]; then
    echo "the active release's provider environments cannot be reused for staging" >&2
    exit 64
  fi
  package_venv_root="$reusable_root"
fi
previous_current="$(readlink -f "$remote_root/current" 2>/dev/null || true)"
current_switched=0
service_stopped=0
service_stop_pending=0
shared_assets_touched=0
candidate_env=""
env_activated=0
role_envs_touched=0
unit_touched=0
migration_stage=""
publisher_target_stage=""
reader_target_stage=""
peer_runtime_access_changed=0
peer_runtime_original_group=""
peer_runtime_original_mode=""
catalog_recovery_started=0
catalog_data_version=""
backup_root="$(mktemp -d /tmp/markethub-deploy-backup.XXXXXX)"
env_backup="$backup_root/markethub.env"
unit_path="/etc/systemd/system/$service_name.service"
unit_backup="$backup_root/markethub.service"
shared_backup="$backup_root/shared"
scripts_existed=0; publisher_existed=0; governance_existed=0
cp "$env_path" "$env_backup"
if sudo -n test -f "$unit_path"; then sudo -n cp "$unit_path" "$unit_backup"; fi
mkdir -p "$shared_backup"
if test -f "$reader_env_path"; then cp -- "$reader_env_path" "$shared_backup/reader.env"; fi
if test -f "$publisher_env_path"; then cp -- "$publisher_env_path" "$shared_backup/publisher.env"; fi
if test -d "$runtime_root/scripts"; then cp -a "$runtime_root/scripts" "$shared_backup/scripts"; scripts_existed=1; fi
if test -d "$runtime_root/publisher"; then cp -a "$runtime_root/publisher" "$shared_backup/publisher"; publisher_existed=1; fi
if sudo -n test -f /usr/local/sbin/markethub-storage-governance; then sudo -n cp /usr/local/sbin/markethub-storage-governance "$shared_backup/governance"; governance_existed=1; fi
restore_peer_runtime_access() {
  if [ "$peer_runtime_access_changed" = 1 ]; then
    sudo -n chgrp "$peer_runtime_original_group" "$runtime_root"
    sudo -n chmod "$peer_runtime_original_mode" "$runtime_root"
    peer_runtime_access_changed=0
  fi
}
health_readback() {
  local expected_release="${1:-}" payload
  payload="$(curl -fsS --retry 20 --retry-delay 2 --retry-connrefused --max-time 5 "$health_url")" || return 1
  printf '%s' "$payload" | python3 -c '
import json, sys
value = json.load(sys.stdin)
if not isinstance(value, dict) or value.get("status") != "ok":
    raise SystemExit("health response status is not ok")
expected = sys.argv[1]
if expected and str(value.get("version", value.get("release", ""))) != expected:
    raise SystemExit("health release version readback mismatch")
' "$expected_release"
}
stop_api() {
  service_stop_pending=1
  python3 -I -B "$release_root/MarketHub/scripts/deploy/stop_markethub_service.py" "$service_name.service" || return 1
  service_stop_pending=0
  service_stopped=1
}
publish_runtime_env() {
  local source="$1" target="$2" incoming
  incoming="$(mktemp -- "$target.activate.XXXXXX")" || return 1
  if sudo -n install -m 0600 -o "$service_user" -g "$service_group" -- "$source" "$incoming" &&
     sudo -n mv -Tf -- "$incoming" "$target"; then
    return 0
  fi
  sudo -n rm -f -- "$incoming" || true
  return 1
}
restore_role_env() {
  if test -f "$1"; then
    publish_runtime_env "$1" "$2"
  else
    sudo -n rm -f -- "$2"
  fi
}
restart_on_exit() {
  restore_peer_runtime_access || true
  if [ -n "$candidate_env" ]; then rm -f -- "$candidate_env" || true; fi
  if [ -n "$migration_stage" ]; then sudo -n rm -rf "$migration_stage" || true; fi
  if [ -n "$publisher_target_stage" ]; then sudo -n rm -f "$publisher_target_stage" || true; fi
  if [ -n "$reader_target_stage" ]; then sudo -n rm -f "$reader_target_stage" || true; fi
  if [ "$service_stop_pending" = 1 ]; then
    echo "service stop could not be verified; leaving the release pointer and service untouched" >&2
    return
  fi
  if [ "$catalog_recovery_started" = 1 ]; then
    if ! stop_api; then
      echo "stock catalog recovery started and service stop could not be verified" >&2
      return
    fi
    rm -f "$remote_archive" || true
    if [ -n "$stock_catalog_bundle" ]; then rm -f "$stock_catalog_bundle" || true; fi
    echo "stock catalog recovery started; refusing incompatible legacy rollback and keeping MarketHub stopped" >&2
    return
  fi
  if [ "$current_switched" = 1 ]; then
    if ! stop_api; then
      echo "candidate service stop could not be verified; retaining its release pointer" >&2
      return
    fi
    if [ -z "$previous_current" ]; then
      echo "no previous release is available for rollback" >&2
      return
    fi
  fi
  if [ "$current_switched" = 1 ] && [ -n "$previous_current" ]; then
    ln -sfn "$previous_current" "$remote_root/current.next"
    mv -Tf "$remote_root/current.next" "$remote_root/current"
  fi
  if [ "$env_activated" = 1 ] && ! publish_runtime_env "$env_backup" "$env_path"; then
    echo "previous environment could not be restored; leaving MarketHub stopped" >&2
    return
  fi
  if [ "$role_envs_touched" = 1 ]; then
    if ! restore_role_env "$shared_backup/reader.env" "$reader_env_path" ||
       ! restore_role_env "$shared_backup/publisher.env" "$publisher_env_path"; then
      echo "previous role environments could not be restored; leaving MarketHub stopped" >&2
      return
    fi
  fi
  if [ "$unit_touched" = 1 ]; then
    if sudo -n test -f "$unit_backup"; then
      sudo -n cp "$unit_backup" "$unit_path" || return 1
    else
      sudo -n rm -f -- "$unit_path" || return 1
    fi
  fi
  if [ "$shared_assets_touched" = 1 ]; then
    rm -rf "$runtime_root/scripts" "$runtime_root/publisher"
    if [ "$scripts_existed" = 1 ]; then cp -a "$shared_backup/scripts" "$runtime_root/scripts"; fi
    if [ "$publisher_existed" = 1 ]; then cp -a "$shared_backup/publisher" "$runtime_root/publisher"; fi
    if [ "$governance_existed" = 1 ]; then sudo -n cp "$shared_backup/governance" /usr/local/sbin/markethub-storage-governance; else sudo -n rm -f /usr/local/sbin/markethub-storage-governance; fi
  fi
  if [ "$service_stopped" = 1 ]; then
    if ! sudo -n systemctl daemon-reload ||
       ! sudo -n systemctl start "$service_name.service" ||
       ! health_readback "$(basename "$previous_current")"; then
      echo "rollback failed: previous release health check also failed" >&2
    fi
  fi
}
trap restart_on_exit EXIT

test -f "$env_path"
mkdir -p "$release_root" "$runtime_root"
tar --no-same-owner -xzf "$remote_archive" -C "$release_root"
printf '{"market_hub_commit":"%s","quote_mux_commit":"%s","quote_mux_packages_commit":"%s"}\n' "$market_hub_commit" "$quote_mux_commit" "$quote_mux_packages_commit" > "$release_root/release-inputs.json"
printf '%s\n' "$archive_sha256" > "$release_root/release-archive.sha256"
find "$release_root/MarketHub" -type f -name '*.sh' -exec chmod 0755 {} +
rm -rf "$release_root/QuoteMux_Packages/quotemux_packages.egg-info" "$release_root/QuoteMux_Packages/build"
service_group="$(id -gn "$service_user")"
sudo -n chown -R "$service_user:$service_group" "$release_root"
(
  # The service and peer-mode database migration need to read the installed code.
  umask 022
  mkdir -p -- "$(dirname "$release_venv")"
  mkdir -- "$release_venv"
  python3 -m venv "$release_venv"
  "$release_python" -m pip install --upgrade pip
  "$release_python" -m pip install -e "$release_root/QuoteMux"
  "$release_python" -m pip install -r "$release_root/MarketHub/requirements.txt"
)
candidate_env="$(mktemp -- "$env_path.candidate.XXXXXX")"
cp -- "$env_path" "$candidate_env"
python3 "$release_root/MarketHub/migrations/storage_v2_20260823/sync_runtime_env.py" \
  --env-file "$candidate_env" \
  --app-root "$remote_root" \
  --runtime-root "$runtime_root" \
  --release-root "$release_root" \
  --package-venv-root "$package_venv_root"
# EnvironmentFile values take precedence over the unit's Environment entries
# on the target host. Keep all release-scoped paths in sync with this atomic
# candidate so the health version and imports cannot resolve to the previous
# current release.
"$release_python" - "$candidate_env" "$release_name" "$release_root" "$package_venv_root" "$release_venv" "$env_path" <<'PY'
from pathlib import Path
import sys

env_path, release_name, release_root, package_venv_root, release_venv, live_env_path = sys.argv[1:]
updates = {
    "MARKETHUB_RELEASE": release_name,
    "MARKETHUB_CODE_ROOT": release_root,
    "MARKETHUB_ENV_PATH": live_env_path,
    "MARKETHUB_PYTHON": f"{release_venv}/bin/python",
    "MARKETHUB_VENV_ROOT": release_venv,
    "PYTHONPATH": (
        f"{release_root}/MarketHub/services/markethub_api:"
        f"{release_root}/QuoteMux/src:"
        f"{release_root}/MarketHub/services/markethub_api/src"
    ),
    "QUOTEMUX_PACKAGE_REPO_SPEC": f"{release_root}/QuoteMux_Packages",
    "QUOTEMUX_PACKAGE_VENV_ROOT": package_venv_root,
}
path = Path(env_path)
lines = path.read_text(encoding="utf-8").splitlines()
seen = set()
rewritten = []
for line in lines:
    key = line.split("=", 1)[0] if "=" in line else ""
    if key in updates:
        rewritten.append(f"{key}={updates[key]}")
        seen.add(key)
    else:
        rewritten.append(line)
for key, value in updates.items():
    if key not in seen:
        rewritten.append(f"{key}={value}")
path.write_text("\n".join(rewritten) + "\n", encoding="utf-8")
PY
set -a
. "$candidate_env"
set +a
resolve_deployment_locks() {
  local configured_runtime lock_path
  configured_runtime="${MARKETHUB_RUNTIME_ROOT:-}"
  case "$configured_runtime" in
    /*) ;;
    *) echo "MARKETHUB_RUNTIME_ROOT must be an explicit absolute directory" >&2; exit 64 ;;
  esac
  case "$configured_runtime" in
    */) echo "MARKETHUB_RUNTIME_ROOT must not end with a slash" >&2; exit 64 ;;
  esac
  if [ "$configured_runtime" != "$runtime_root" ]; then
    echo "MARKETHUB_RUNTIME_ROOT does not match the deployment runtime root" >&2
    exit 64
  fi
  maintenance_lock_path="${MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK:-$configured_runtime/audit/stock-bar-maintenance.lock}"
  global_update_lock_path="${MARKETHUB_GLOBAL_UPDATE_LOCK_PATH:-$configured_runtime/locks/global-data-update.lock}"
  for lock_path in "$global_update_lock_path" "$maintenance_lock_path"; do
    case "$lock_path" in
      /*) ;;
      *) echo "deployment lock must be an absolute file path: $lock_path" >&2; exit 64 ;;
    esac
    case "$lock_path" in
      */) echo "deployment lock must not end with a slash: $lock_path" >&2; exit 64 ;;
    esac
  done
}
acquire_deployment_locks() {
  local deadline remaining lock_path pending_owner
  mkdir -p -- "$(dirname "$global_update_lock_path")" "$(dirname "$maintenance_lock_path")"
  for lock_path in "$global_update_lock_path" "$maintenance_lock_path"; do
    if { [ -e "$lock_path" ] || [ -L "$lock_path" ]; } && ! [ -f "$lock_path" ]; then
      echo "deployment lock is not a regular file: $lock_path" >&2
      exit 64
    fi
  done
  exec 7>>"$global_update_lock_path"
  exec 8>>"$maintenance_lock_path"
  if [ /proc/$$/fd/7 -ef /proc/$$/fd/8 ]; then
    echo "global update and stock-bar maintenance locks resolve to the same file" >&2
    exit 64
  fi
  # A global update may still need the maintenance lock while it drains.
  deadline=$((SECONDS + capture_drain_timeout_seconds))
  if ! flock -w "$capture_drain_timeout_seconds" -x 7; then
    echo "global data update is still active or its lock is unavailable" >&2
    exit 75
  fi
  remaining=$((deadline - SECONDS))
  if [ "$remaining" -lt 0 ]; then remaining=0; fi
  if ! flock -w "$remaining" -x 8; then
    echo "stock-bar maintenance is still active or its lock is unavailable" >&2
    exit 75
  fi
  if ! [ "$global_update_lock_path" -ef /proc/$$/fd/7 ] ||
     ! [ "$maintenance_lock_path" -ef /proc/$$/fd/8 ]; then
    echo "a deployment lock file was replaced while waiting" >&2
    exit 75
  fi
  pending_owner="$runtime_root/data-update/pending-due-owner"
  if { [ -d "$(dirname "$pending_owner")" ] && ! [ -x "$(dirname "$pending_owner")" ]; } ||
     [ -e "$pending_owner" ] || [ -L "$pending_owner" ]; then
    echo "previous due capture outcome is unverified; deployment will not stop the service" >&2
    exit 75
  fi
}
resolve_deployment_locks
acquire_deployment_locks
if [ "$(readlink -f "$remote_root/current" 2>/dev/null || true)" != "$previous_current" ] ||
   ! cmp -s -- "$env_backup" "$env_path"; then
  echo "the live release or environment changed during staging" >&2
  exit 75
fi
application_db_owner="$MARKETHUB_DB_USER"
# 环境文件可能保留旧 current 的包源，安装当前 release 前必须以本次发布目录为准。
export QUOTEMUX_PACKAGE_REPO_SPEC="$release_root/QuoteMux_Packages"
export MARKETHUB_RUNTIME_ROOT="$runtime_root"
export MARKETHUB_ENV_PATH="$candidate_env"
export MARKETHUB_VENV_ROOT="$release_venv"
export MARKETHUB_PYTHON="$release_python"
export QUOTEMUX_PACKAGE_VENV_ROOT="$package_venv_root"
export QUOTEMUX_ALLOW_LOCAL_PACKAGE_REPO=true
if [ -n "$reuse_package_venv_root" ]; then
  # Reused provider environments already carry their runtime dependencies;
  # install the release source without forcing an online dependency refresh.
  export QUOTEMUX_RUNTIME_INSTALL_NO_DEPS=true
fi
export PYTHONPATH="$release_root/MarketHub/services/markethub_api:$release_root/QuoteMux/src:$release_root/MarketHub/services/markethub_api/src"
mkdir -p -- "$package_venv_root"
"$release_python" "$release_root/MarketHub/scripts/deploy/install_all_packages.py"
"$release_python" -m pip check
catalog_common_args=()
if [ -n "$stock_catalog_bundle" ]; then
  test -f "$stock_catalog_bundle"
  catalog_common_args=(
    --bundle "$stock_catalog_bundle"
    --run-key "$stock_catalog_run_key"
    --release-inputs "$release_root/release-inputs.json"
    --expected-market-hub-commit "$market_hub_commit"
    --expected-quote-mux-commit "$quote_mux_commit"
    --expected-quote-mux-packages-commit "$quote_mux_packages_commit"
  )
  while IFS= read -r dirty_version; do
    if [ -n "$dirty_version" ]; then
      catalog_common_args+=(--known-dirty-data-version "$dirty_version")
    fi
  done < <(
    printf '%s' "$stock_catalog_dirty_base64" |
      base64 --decode --ignore-garbage |
      "$release_python" -c 'import json,sys; [print(value) for value in json.load(sys.stdin)]'
  )
  catalog_preflight_json="$(
    "$release_python" \
      "$release_root/MarketHub/migrations/stock_catalog_recovery_v1_20260910/release_migration.py" \
      preflight "${catalog_common_args[@]}" --health-url "$health_url"
  )"
  printf 'stock catalog recovery preflight: %s\n' "$catalog_preflight_json"
fi
run_privileged_migration() {
role_envs_touched=1
publisher_stage=""
reader_stage=""
case "$migration_mode" in
  peer)
    sudo -n -u postgres true
    : "${MARKETHUB_DB_HOST:?MARKETHUB_DB_HOST is required for TCP role probes}"
    : "${MARKETHUB_DB_PORT:?MARKETHUB_DB_PORT is required for peer migration}"
    : "${MARKETHUB_DB_NAME:?MARKETHUB_DB_NAME is required for peer migration}"
    sudo -n -u postgres test -S "/var/run/postgresql/.s.PGSQL.$MARKETHUB_DB_PORT"
    migration_stage="$(mktemp -d "/tmp/${service_name}-${release_name}-quotemux.XXXXXX")"
    publisher_stage="$migration_stage/publisher.env"
    reader_stage="$migration_stage/reader.env"
    mkdir -p "$migration_stage/code"
    mkdir -p "$migration_stage/code/services"
    cp -a "$release_root/QuoteMux/src/quotemux" "$migration_stage/code/quotemux"
    install -m 0644 "$release_root/MarketHub/migrations/quotemux_futures_partial_v1_20260826/release_migration.py" "$migration_stage/code/release_migration.py"
    install -m 0644 "$release_root/MarketHub/migrations/stock_name_history_snapshot_v1_20260911/release_migration.py" "$migration_stage/code/stock_name_history_release_migration.py"
    install -m 0644 "$release_root/MarketHub/services/markethub_api/src/services/__init__.py" "$migration_stage/code/services/__init__.py"
    install -m 0644 "$release_root/MarketHub/services/markethub_api/src/services/stock_name_history_publication.py" "$migration_stage/code/services/stock_name_history_publication.py"
    if test -f "$publisher_env_path"; then cp "$publisher_env_path" "$publisher_stage"; fi
    if test -f "$reader_env_path"; then cp "$reader_env_path" "$reader_stage"; fi
    sudo -n chown -R postgres:postgres "$migration_stage"
    sudo -n chmod 0700 "$migration_stage"
    # The runtime root may intentionally be 0700. Grant postgres only temporary
    # directory traversal so peer-mode migration can execute the shared venv.
    peer_runtime_original_group="$(stat -c %G "$runtime_root")"
    peer_runtime_original_mode="$(stat -c %a "$runtime_root")"
    peer_runtime_access_changed=1
    sudo -n chgrp postgres "$runtime_root"
    sudo -n chmod g+x "$runtime_root"
    sudo -n -u postgres env \
      MARKETHUB_QUOTEMUX_FUTURES_PARTIAL_MIGRATION_PEER=1 \
      MARKETHUB_QUOTEMUX_FUTURES_PARTIAL_MIGRATION_DB_SOCKET_DIR=/var/run/postgresql \
      MARKETHUB_QUOTEMUX_FUTURES_PARTIAL_MIGRATION_DB_HOST="$MARKETHUB_DB_HOST" \
      MARKETHUB_QUOTEMUX_FUTURES_PARTIAL_MIGRATION_DB_PORT="$MARKETHUB_DB_PORT" \
      MARKETHUB_QUOTEMUX_FUTURES_PARTIAL_MIGRATION_DB_NAME="$MARKETHUB_DB_NAME" \
      MARKETHUB_QUOTEMUX_FUTURES_PARTIAL_PUBLISHER_ENV="$publisher_stage" \
      MARKETHUB_QUOTEMUX_PUBLIC_READER_ENV="$reader_stage" \
      MARKETHUB_HEALTH_URL="$health_url" \
      MARKETHUB_QUOTEMUX_FUTURES_PARTIAL_SKIP_HEALTH_SNAPSHOT=1 \
      PYTHONPATH="$migration_stage/code" \
      "$release_python" "$migration_stage/code/release_migration.py"
    reader_role="$(sudo -n -u postgres sed -n 's/^QUOTEMUX_READ_DB_USER=//p' "$reader_stage" | tail -n 1)"
    test -n "$reader_role"
    set +e
    stock_name_history_verify_json="$(sudo -n -u postgres env \
      PYTHONPATH="$migration_stage/code" \
      "$release_python" "$migration_stage/code/stock_name_history_release_migration.py" verify \
      --db-host /var/run/postgresql \
      --db-port "$MARKETHUB_DB_PORT" \
      --db-name "$MARKETHUB_DB_NAME" \
      --owner-role "$application_db_owner" \
      --reader-role "$reader_role" 2>&1)"
    stock_name_history_verify_status=$?
    set -e
    if [ "$stock_name_history_verify_status" = 0 ]; then
      printf 'stock name history snapshot verify (reused): %s\n' "$stock_name_history_verify_json"
    else
      printf 'stock name history snapshot verify unavailable; applying migration: %s\n' "$stock_name_history_verify_json"
      sudo -n -u postgres env \
        PYTHONPATH="$migration_stage/code" \
        "$release_python" "$migration_stage/code/stock_name_history_release_migration.py" apply \
        --db-host /var/run/postgresql \
        --db-port "$MARKETHUB_DB_PORT" \
        --db-name "$MARKETHUB_DB_NAME" \
        --owner-role "$application_db_owner" \
        --reader-role "$reader_role"
    fi
    restore_peer_runtime_access
    publisher_target_stage="${publisher_env_path}.${release_name}.new"
    reader_target_stage="${reader_env_path}.${release_name}.new"
    sudo -n install -o "$service_user" -g "$service_group" -m 0600 "$publisher_stage" "$publisher_target_stage"
    sudo -n install -o "$service_user" -g "$service_group" -m 0600 "$reader_stage" "$reader_target_stage"
    sudo -n mv -Tf "$publisher_target_stage" "$publisher_env_path"
    publisher_target_stage=""
    sudo -n mv -Tf "$reader_target_stage" "$reader_env_path"
    reader_target_stage=""
    sudo -n rm -rf "$migration_stage"
    migration_stage=""
    ;;
  env)
    test -f "$migration_env_path"
    migration_stage="$(mktemp -d "/tmp/${service_name}-${release_name}-quotemux.XXXXXX")"
    publisher_stage="$migration_stage/publisher.env"
    reader_stage="$migration_stage/reader.env"
    if test -f "$publisher_env_path"; then cp "$publisher_env_path" "$publisher_stage"; fi
    if test -f "$reader_env_path"; then cp "$reader_env_path" "$reader_stage"; fi
    chmod 0700 "$migration_stage"
    set -a
    . "$migration_env_path"
    set +a
    MARKETHUB_QUOTEMUX_FUTURES_PARTIAL_PUBLISHER_ENV="$publisher_stage" \
      MARKETHUB_QUOTEMUX_PUBLIC_READER_ENV="$reader_stage" \
      MARKETHUB_HEALTH_URL="$health_url" \
    MARKETHUB_QUOTEMUX_FUTURES_PARTIAL_SKIP_HEALTH_SNAPSHOT=1 \
      "$release_python" "$release_root/MarketHub/migrations/quotemux_futures_partial_v1_20260826/release_migration.py"
    reader_role="$(sed -n 's/^QUOTEMUX_READ_DB_USER=//p' "$reader_stage" | tail -n 1)"
    test -n "$reader_role"
    set +e
    stock_name_history_verify_json="$(PYTHONPATH="$release_root/MarketHub/services/markethub_api/src" \
      PGUSER="$MARKETHUB_DB_USER" PGPASSWORD="$MARKETHUB_DB_PASSWORD" \
      "$release_python" \
      "$release_root/MarketHub/migrations/stock_name_history_snapshot_v1_20260911/release_migration.py" verify \
      --db-host "$MARKETHUB_DB_HOST" \
      --db-port "$MARKETHUB_DB_PORT" \
      --db-name "$MARKETHUB_DB_NAME" \
      --owner-role "$application_db_owner" \
      --reader-role "$reader_role" 2>&1)"
    stock_name_history_verify_status=$?
    set -e
    if [ "$stock_name_history_verify_status" = 0 ]; then
      printf 'stock name history snapshot verify (reused): %s\n' "$stock_name_history_verify_json"
    else
      printf 'stock name history snapshot verify unavailable; applying migration: %s\n' "$stock_name_history_verify_json"
      PYTHONPATH="$release_root/MarketHub/services/markethub_api/src" \
        PGUSER="$MARKETHUB_DB_USER" PGPASSWORD="$MARKETHUB_DB_PASSWORD" \
        "$release_python" \
        "$release_root/MarketHub/migrations/stock_name_history_snapshot_v1_20260911/release_migration.py" apply \
        --db-host "$MARKETHUB_DB_HOST" \
        --db-port "$MARKETHUB_DB_PORT" \
        --db-name "$MARKETHUB_DB_NAME" \
        --owner-role "$application_db_owner" \
        --reader-role "$reader_role"
    fi
    publisher_target_stage="${publisher_env_path}.${release_name}.new"
    reader_target_stage="${reader_env_path}.${release_name}.new"
    sudo -n install -o "$service_user" -g "$service_group" -m 0600 "$publisher_stage" "$publisher_target_stage"
    sudo -n install -o "$service_user" -g "$service_group" -m 0600 "$reader_stage" "$reader_target_stage"
    sudo -n mv -Tf "$publisher_target_stage" "$publisher_env_path"
    publisher_target_stage=""
    sudo -n mv -Tf "$reader_target_stage" "$reader_env_path"
    reader_target_stage=""
    rm -rf "$migration_stage"
    migration_stage=""
    ;;
  *) echo "unsupported QuoteMux privileged migration mode: $migration_mode" >&2; exit 2 ;;
esac
test -f "$reader_env_path"
test "$(stat -c %a "$reader_env_path")" = 600
test "$(stat -c %U "$reader_env_path")" = "$service_user"
test "$(stat -c %G "$reader_env_path")" = "$service_group"
test -f "$publisher_env_path"
test "$(stat -c %a "$publisher_env_path")" = 600
test "$(stat -c %U "$publisher_env_path")" = "$service_user"
test "$(stat -c %G "$publisher_env_path")" = "$service_group"
}
# 旧 API 仍在线时完成 staged install 并等待当前合法持锁 capture 自行完成；
# 只有停旧服务阻断新 capture 后才执行 privileged migration。
capture_drain_deadline=$((SECONDS + capture_drain_timeout_seconds))
while true; do
  set +e
  capture_reconcile_json="$("$release_python" -c 'import json; from quotemux.store import reconcile_stale_capture_runs; result = reconcile_stale_capture_runs(); print(json.dumps(result, ensure_ascii=False)); raise SystemExit(20 if result["active_capability_ids"] else 0)')"
  capture_reconcile_status=$?
  set -e
  printf 'capture run reconciliation: %s\n' "$capture_reconcile_json"
  if [ "$capture_reconcile_status" = 0 ]; then break; fi
  if [ "$capture_reconcile_status" != 20 ]; then
    echo "capture reconciliation failed with status $capture_reconcile_status" >&2
    exit "$capture_reconcile_status"
  fi
  if [ "$SECONDS" -ge "${capture_drain_deadline:=$SECONDS}" ]; then
    if [ "$allow_capture_drain_service_stop" != 1 ]; then
      echo "active QuoteMux capture locks did not drain within ${capture_drain_timeout_seconds}s; keeping old release active" >&2
      exit 20
    fi
    echo "capture drain timeout reached; operator-authorized controlled service stop begins" >&2
    break
  fi
  sleep "$capture_drain_retry_seconds"
done
# Confirm the old release is healthy before deliberately stopping it; post-start
# health is checked after the atomic current switch below.
if [ "$capture_reconcile_status" = 0 ]; then
  if [ -n "$previous_current" ]; then
    health_readback "$(basename "$previous_current")"
  else
    health_readback
  fi
fi
stop_api
capture_post_stop_deadline=$((SECONDS + capture_drain_timeout_seconds))
while true; do
  set +e
  capture_reconcile_json="$("$release_python" -c 'import json; from quotemux.store import reconcile_stale_capture_runs; result = reconcile_stale_capture_runs(); print(json.dumps(result, ensure_ascii=False)); raise SystemExit(20 if result["active_capability_ids"] else 0)')"
  capture_reconcile_status=$?
  set -e
  printf 'capture run reconciliation after stop: %s\n' "$capture_reconcile_json"
  if [ "$capture_reconcile_status" = 0 ]; then break; fi
  if [ "$capture_reconcile_status" != 20 ]; then
    echo "post-stop capture reconciliation failed with status $capture_reconcile_status" >&2
    exit "$capture_reconcile_status"
  fi
  if [ "$SECONDS" -ge "${capture_post_stop_deadline:=$((SECONDS + capture_drain_timeout_seconds))}" ]; then
    echo "capture locks persisted after controlled service stop; restoring old release" >&2
    exit 20
  fi
  sleep "$capture_drain_retry_seconds"
done
mkdir -p "$runtime_root/type=cache"
sudo -n chown -R "$(id -un):$(id -gn)" "$runtime_root/type=cache" || true
"$release_python" "$release_root/MarketHub/scripts/deploy/bootstrap_database.py"
# Install the release-owned backfill entrypoints while the writer lock is held
# and the shared scripts backup can still be restored on failure.
shared_assets_touched=1
MARKETHUB_RUNTIME_ROOT="$runtime_root" "$release_python" -I -B "$release_root/MarketHub/install_markethub.py" --stock-backfill-scripts-only
run_privileged_migration
# Complete all release-owned database migrations before the atomic current switch.
"$release_python" "$release_root/MarketHub/migrations/live_stock_bar_v1_20260902/release_migration.py" apply
"$release_python" "$release_root/MarketHub/migrations/live_stock_bar_v2_20260902/release_migration.py" apply
if [ -n "$stock_catalog_bundle" ]; then
  catalog_recovery_started=1
  catalog_apply_json="$(
    "$release_python" \
      "$release_root/MarketHub/migrations/stock_catalog_recovery_v1_20260910/release_migration.py" \
      apply "${catalog_common_args[@]}" --apply-token SPEC-3-CONTROLLER-APPLY
  )"
  printf 'stock catalog recovery apply: %s\n' "$catalog_apply_json"
  catalog_data_version="$(
    printf '%s' "$catalog_apply_json" |
      "$release_python" -c 'import json,sys; value=json.load(sys.stdin)["publication"]["data_version"]; assert value; print(value)'
  )"
fi
# 某些构建后端会在源码包目录重新生成 egg-info；发布产物不允许带入 root-owned 构建目录。
rm -rf "$release_root/QuoteMux_Packages/quotemux_packages.egg-info"
rm -rf "$release_root/QuoteMux_Packages/build"
rm -rf "$release_root/QuoteMux/src/quotemux.egg-info"
rm -rf "$release_root/QuoteMux/build"
sudo -n chown -R "$service_user:$service_group" "$release_root"
env_activated=1
publish_runtime_env "$candidate_env" "$env_path"
rm -f -- "$candidate_env"
candidate_env=""
export MARKETHUB_ENV_PATH="$env_path"
ln -sfn "$release_root" "$remote_root/current.next"
mv -Tf "$remote_root/current.next" "$remote_root/current"
current_switched=1
cat >/tmp/markethub-service <<UNIT
[Unit]
Description=MarketHub API
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=simple
User=$service_user
Group=$service_group
WorkingDirectory=$remote_root/current/MarketHub/services/markethub_api
EnvironmentFile=$env_path
# The QuoteMux partial reader has a distinct least-privilege credential and
# is generated by the staged privileged migration before this atomic switch.
EnvironmentFile=$reader_env_path
Environment=MARKETHUB_RUNTIME_ROOT=$runtime_root
Environment=MARKETHUB_DATA_ROOT=$runtime_root/store
Environment=MARKETHUB_RELEASE=$release_name
# Keep QuoteMux's configuration state separate from MarketHub's data/runtime
# root.  Production profiles and their audit history live under this directory.
Environment=QUOTEMUX_RUNTIME_ROOT=$runtime_root/runtime
Environment=PYTHONPATH=$remote_root/current/MarketHub/services/markethub_api:$remote_root/current/QuoteMux/src:$remote_root/current/MarketHub/services/markethub_api/src
Environment=QUOTEMUX_PACKAGE_REPO_SPEC=$remote_root/current/QuoteMux_Packages
Environment=QUOTEMUX_PACKAGE_VENV_ROOT=$package_venv_root
ExecStart=$release_python $remote_root/current/MarketHub/services/markethub_api/app.py
Restart=always
RestartSec=5
KillSignal=SIGTERM
KillMode=mixed
SendSIGKILL=no
# Signal the API and allow its provider workers to finish without forced termination.
TimeoutStopSec=180s
MemoryHigh=12G
MemoryMax=18G
MemorySwapMax=2G
OOMPolicy=stop

[Install]
WantedBy=multi-user.target
UNIT
unit_touched=1
sudo -n install -m 0644 /tmp/markethub-service "$unit_path"
sudo -n systemctl daemon-reload
sudo -n systemctl enable "$service_name.service"
sudo -n systemctl start "$service_name.service"
for attempt in $(seq 1 20); do
  if health_readback "$release_name"; then
    api_base="${health_url%/api/health}"
    health_payload="$(curl -fsS "$health_url")"
    stock_data_version="$(printf '%s' "$health_payload" | "$release_python" -c 'import json, sys, urllib.parse; value = json.load(sys.stdin).get("data_version"); assert isinstance(value, str) and value; print(urllib.parse.quote(value, safe=""))')"
    if [ -n "$catalog_data_version" ] && [ "$stock_data_version" != "$catalog_data_version" ]; then
      echo "stock catalog recovery data_version mismatch: expected=$catalog_data_version actual=$stock_data_version" >&2
      exit 1
    fi
    if [ -n "$stock_catalog_bundle" ]; then
      catalog_verify_json="$(
        "$release_python" \
          "$release_root/MarketHub/migrations/stock_catalog_recovery_v1_20260910/release_migration.py" \
          verify "${catalog_common_args[@]}" --expected-data-version "$catalog_data_version"
      )"
      printf 'stock catalog recovery verify: %s\n' "$catalog_verify_json"
    fi
    curl -fsS "$api_base/api/stocks/name-history?limit=1&offset=0&data_version=$stock_data_version" |
      "$release_python" -c 'import json,sys; value=json.load(sys.stdin); assert value["data_version"] and value["total"] >= 1 and len(value["items"]) == 1'
    curl -fsS "$api_base/api/stocks/quotes?code=600000&freq=1d&count=1&data_version=$stock_data_version" >/dev/null
    strict_status="$(curl -sS -o /tmp/markethub-strict-futures.json -w '%{http_code}' "$api_base/api/futures/quotes/1m?codes=ag,al,AP,CF,cu,hc,i,j,m,MA,ni,p,ru,sc,T,TA,TF,v,y,lh,SA,ao,si&series_type=back_adjusted_continuous&start_time=2012-01-01%2009%3A01%3A00&end_time=2026-08-11%2015%3A00%3A00")"
    if [ "$strict_status" != 409 ]; then
      echo "strict futures readiness expected HTTP 409, got $strict_status" >&2
      exit 1
    fi
    mkdir -p "$runtime_root/scripts" "$runtime_root/publisher"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/global-data-update.sh" "$runtime_root/scripts/global-data-update.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/global-data-update-with-health.sh" "$runtime_root/scripts/global-data-update-with-health.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/data-health-check.sh" "$runtime_root/scripts/data-health-check.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/publication_health_gate.py" "$runtime_root/scripts/publication_health_gate.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/stock-intraday-capture-with-health.sh" "$runtime_root/scripts/stock-intraday-capture-with-health.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/stock-suspension-eligibility-reconcile.sh" "$runtime_root/scripts/stock-suspension-eligibility-reconcile.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/maintenance/reconcile_stock_intraday_suspensions.py" "$runtime_root/scripts/reconcile-stock-intraday-suspensions.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/maintenance/run_stock_intraday_gap_backfill.py" "$runtime_root/scripts/run-stock-intraday-gap-backfill.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/maintenance/upsert_stock_30m_from_complete_1m.py" "$runtime_root/scripts/upsert-stock-30m-from-complete-1m.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/maintenance/capture_index_observation.py" "$runtime_root/scripts/capture-index-observation.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/reconcile_task_center.py" "$runtime_root/scripts/reconcile_task_center.py"
    "$release_python" "$runtime_root/scripts/reconcile_task_center.py"
    "$release_python" "$runtime_root/scripts/reconcile_task_center.py" --task suspension
    install -m 0755 "$remote_root/current/MarketHub/scripts/local/monitor_stock_backfill_chain.sh" "$runtime_root/scripts/monitor_stock_backfill_chain.sh"
    cat >/tmp/markethub-stock-backfill-monitor.service <<MONITOR_SERVICE
[Unit]
Description=MarketHub stock backfill chain monitor
After=markethub-api.service

[Service]
Type=oneshot
Environment=MARKETHUB_BACKFILL_MEMORY_RESTART_BYTES=6442450944
ExecStart=$runtime_root/scripts/monitor_stock_backfill_chain.sh
MONITOR_SERVICE
    cat >/tmp/markethub-stock-backfill-monitor.timer <<MONITOR_TIMER
[Unit]
Description=Run MarketHub stock backfill chain monitor every 30 seconds

[Timer]
OnBootSec=30s
OnUnitActiveSec=30s
AccuracySec=3s
Unit=markethub-stock-backfill-monitor.service
Persistent=true

[Install]
WantedBy=timers.target
MONITOR_TIMER
    sudo -n install -m 0644 /tmp/markethub-stock-backfill-monitor.service /etc/systemd/system/markethub-stock-backfill-monitor.service
    sudo -n install -m 0644 /tmp/markethub-stock-backfill-monitor.timer /etc/systemd/system/markethub-stock-backfill-monitor.timer
    sudo -n systemctl daemon-reload
    sudo -n systemctl enable --now markethub-stock-backfill-monitor.timer
    cat >/tmp/markethub-stock-intraday-gap-backfill.service <<GAP_SERVICE
[Unit]
Description=Bounded MarketHub stock 1m historical gap backfill
After=network-online.target markethub-api.service
Wants=network-online.target
Requires=markethub-api.service

[Service]
Type=oneshot
User=$service_user
Group=$service_group
WorkingDirectory=$runtime_root
EnvironmentFile=$env_path
ExecStart=$release_python $runtime_root/scripts/run-stock-intraday-gap-backfill.py --batch-size 50 --max-batches 500 --stop-at-utc 15:40
Nice=10
TimeoutStartSec=2h20min
MemoryMax=1G
GAP_SERVICE
    cat >/tmp/${release_name}-markethub-stock-intraday-gap-backfill.timer <<GAP_TIMER
[Unit]
Description=Run stock 1m historical gap backfill after daily capture

[Timer]
OnCalendar=*-*-* 13:30:00 UTC
OnCalendar=*-*-* 14:00:00 UTC
OnCalendar=*-*-* 14:15:00 UTC
Persistent=false
AccuracySec=1min
Unit=markethub-stock-intraday-gap-backfill.service

[Install]
WantedBy=timers.target
GAP_TIMER
    cat >/tmp/${release_name}-markethub-stock-intraday-gap-backfill-postclose.service <<GAP_POSTCLOSE_SERVICE
[Unit]
Description=Bounded post-close MarketHub stock 1m historical gap backfill
After=network-online.target markethub-api.service
Wants=network-online.target
Requires=markethub-api.service

[Service]
Type=oneshot
User=$service_user
Group=$service_group
WorkingDirectory=$runtime_root
EnvironmentFile=$env_path
ExecStart=$release_python $runtime_root/scripts/run-stock-intraday-gap-backfill.py --batch-size 50 --max-batches 500 --stop-at-utc 11:00
Nice=10
TimeoutStartSec=1h45min
MemoryMax=1G
GAP_POSTCLOSE_SERVICE
    cat >/tmp/${release_name}-markethub-stock-intraday-gap-backfill-postclose.timer <<GAP_POSTCLOSE_TIMER
[Unit]
Description=Run stock 1m historical gap backfill after close and global update

[Timer]
OnCalendar=*-*-* 09:30:00 UTC
Persistent=false
AccuracySec=1min
Unit=markethub-stock-intraday-gap-backfill-postclose.service

[Install]
WantedBy=timers.target
GAP_POSTCLOSE_TIMER
    cat >/tmp/${release_name}-markethub-stock-intraday-gap-backfill-preopen.service <<GAP_PREOPEN_SERVICE
[Unit]
Description=Bounded pre-open MarketHub stock 1m historical gap backfill
After=network-online.target markethub-api.service
Wants=network-online.target
Requires=markethub-api.service

[Service]
Type=oneshot
User=$service_user
Group=$service_group
WorkingDirectory=$runtime_root
EnvironmentFile=$env_path
ExecStart=$release_python $runtime_root/scripts/run-stock-intraday-gap-backfill.py --batch-size 50 --max-batches 500 --stop-at-utc 23:45
Nice=10
TimeoutStartSec=1h45min
MemoryMax=1G
GAP_PREOPEN_SERVICE
    cat >/tmp/${release_name}-markethub-stock-intraday-gap-backfill-preopen.timer <<GAP_PREOPEN_TIMER
[Unit]
Description=Run stock 1m historical gap backfill before the next market open

[Timer]
OnCalendar=*-*-* 22:15:00 UTC
Persistent=false
AccuracySec=1min
Unit=markethub-stock-intraday-gap-backfill-preopen.service

[Install]
WantedBy=timers.target
GAP_PREOPEN_TIMER
    cat >/tmp/markethub-stock-30m-from-1m.service <<BAR_30M_SERVICE
[Unit]
Description=Derive missing stock 30m days from complete real 1m facts
After=network-online.target postgresql.service markethub-api.service
Wants=network-online.target
Requires=markethub-api.service

[Service]
Type=oneshot
User=$service_user
Group=$service_group
WorkingDirectory=$runtime_root
EnvironmentFile=$env_path
ExecStart=$release_python $runtime_root/scripts/upsert-stock-30m-from-complete-1m.py --max-days 10
Nice=10
TimeoutStartSec=15min
MemoryMax=2G
BAR_30M_SERVICE
    cat >/tmp/markethub-stock-30m-from-1m.timer <<BAR_30M_TIMER
[Unit]
Description=Derive 30m after the daily stock 1m capture

[Timer]
OnCalendar=*-*-* 14:30:00 UTC
OnCalendar=*-*-* 15:30:00 UTC
OnCalendar=*-*-* 17:30:00 UTC
Persistent=true
AccuracySec=1min
Unit=markethub-stock-30m-from-1m.service

[Install]
WantedBy=timers.target
BAR_30M_TIMER
    sudo -n install -m 0644 /tmp/markethub-stock-intraday-gap-backfill.service /etc/systemd/system/markethub-stock-intraday-gap-backfill.service
    sudo -n install -m 0644 /tmp/${release_name}-markethub-stock-intraday-gap-backfill.timer /etc/systemd/system/markethub-stock-intraday-gap-backfill.timer
    sudo -n install -m 0644 /tmp/${release_name}-markethub-stock-intraday-gap-backfill-postclose.service /etc/systemd/system/markethub-stock-intraday-gap-backfill-postclose.service
    sudo -n install -m 0644 /tmp/${release_name}-markethub-stock-intraday-gap-backfill-postclose.timer /etc/systemd/system/markethub-stock-intraday-gap-backfill-postclose.timer
    sudo -n install -m 0644 /tmp/${release_name}-markethub-stock-intraday-gap-backfill-preopen.service /etc/systemd/system/markethub-stock-intraday-gap-backfill-preopen.service
    sudo -n install -m 0644 /tmp/${release_name}-markethub-stock-intraday-gap-backfill-preopen.timer /etc/systemd/system/markethub-stock-intraday-gap-backfill-preopen.timer
    sudo -n install -m 0644 /tmp/markethub-stock-30m-from-1m.service /etc/systemd/system/markethub-stock-30m-from-1m.service
    sudo -n install -m 0644 /tmp/markethub-stock-30m-from-1m.timer /etc/systemd/system/markethub-stock-30m-from-1m.timer
    cat >/tmp/markethub-index-observation.service <<INDEX_OBSERVATION_SERVICE
[Unit]
Description=MarketHub daily PostgreSQL index observation
After=postgresql@16-main.service
Requires=postgresql@16-main.service

[Service]
Type=oneshot
User=$service_user
Group=$service_group
EnvironmentFile=$env_path
ExecStart=$release_python $runtime_root/scripts/capture-index-observation.py --output-root $runtime_root/observability/indexes
NoNewPrivileges=true
PrivateTmp=true
INDEX_OBSERVATION_SERVICE
    cat >/tmp/markethub-index-observation.timer <<INDEX_OBSERVATION_TIMER
[Unit]
Description=Run MarketHub index observation after each trading-day window

[Timer]
OnCalendar=*-*-* 21:30:00 Asia/Shanghai
Persistent=true
RandomizedDelaySec=120
Unit=markethub-index-observation.service

[Install]
WantedBy=timers.target
INDEX_OBSERVATION_TIMER
    sudo -n install -m 0644 /tmp/markethub-index-observation.service /etc/systemd/system/markethub-index-observation.service
    sudo -n install -m 0644 /tmp/markethub-index-observation.timer /etc/systemd/system/markethub-index-observation.timer
    sudo -n systemctl daemon-reload
    sudo -n systemctl enable --now markethub-stock-intraday-gap-backfill.timer markethub-stock-intraday-gap-backfill-postclose.timer markethub-stock-intraday-gap-backfill-preopen.timer markethub-stock-30m-from-1m.timer markethub-index-observation.timer
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/update-futures-1m.sh" "$runtime_root/scripts/update-futures-1m.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/maintenance/manage_formal_export_freeze.sh" "$runtime_root/scripts/manage-formal-export-freeze.sh"
    install -m 0755 "$remote_root/current/MarketHub/migrations/storage_v2_20260823/cleanup_after_migration.sh" "$runtime_root/scripts/storage-v2-cleanup-after-migration.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/publisher/publish_stock_daily_parquet.py" "$runtime_root/publisher/publish_stock_daily_parquet.py"
    install -m 0644 "$remote_root/current/MarketHub/scripts/publisher/stock_daily_partition_lifecycle.py" "$runtime_root/publisher/stock_daily_partition_lifecycle.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/maintenance/manage_stock_daily_partitions.py" "$runtime_root/scripts/manage-stock-daily-partitions.py"
    sudo -n install -m 0755 "$remote_root/current/MarketHub/scripts/maintenance/storage-governance.sh" /usr/local/sbin/markethub-storage-governance
    cat >/tmp/markethub-live-bar-recovery.service <<RECOVERY_SERVICE
[Unit]
Description=MarketHub live Bar recovery
After=network-online.target postgresql.service

[Service]
Type=oneshot
User=$service_user
Group=$service_group
EnvironmentFile=$env_path
Environment=MARKETHUB_RUNTIME_ROOT=$runtime_root
Environment=QUOTEMUX_RUNTIME_ROOT=$runtime_root
Environment=PYTHONPATH=$remote_root/current/QuoteMux/src
Environment=QUOTEMUX_PACKAGE_REPO_SPEC=$remote_root/current/QuoteMux_Packages
Environment=QUOTEMUX_PACKAGE_VENV_ROOT=$package_venv_root
ExecStart=$release_python -m quotemux.live_bars_worker --recover
RECOVERY_SERVICE
    cat >/tmp/markethub-live-bar-recovery.timer <<RECOVERY_TIMER
[Unit]
Description=Run MarketHub live Bar recovery every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
Persistent=true

[Install]
WantedBy=timers.target
RECOVERY_TIMER
    sudo -n install -m 0644 /tmp/markethub-live-bar-recovery.service /etc/systemd/system/markethub-live-bar-recovery.service
    sudo -n install -m 0644 /tmp/markethub-live-bar-recovery.timer /etc/systemd/system/markethub-live-bar-recovery.timer
    sudo -n systemctl daemon-reload
    sudo -n systemctl enable --now markethub-live-bar-recovery.timer
    current_switched=0
    trap - EXIT
    rm -f "$remote_archive" /tmp/markethub-service /tmp/markethub-live-bar-recovery.service /tmp/markethub-live-bar-recovery.timer
    if [ -n "$stock_catalog_bundle" ]; then rm -f "$stock_catalog_bundle"; fi
    exit 0
  fi
  sleep 2
done
if [ "$catalog_recovery_started" = 1 ]; then
  echo "new MarketHub release failed health check after catalog recovery; keeping service stopped" >&2
else
  echo "new MarketHub release failed health check; restoring previous current release" >&2
fi
exit 1
'@
$encodedRemoteScript = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($remoteScript.Replace("`r", "")))
$captureDrainServiceStopFlag = if ($AllowCaptureDrainServiceStop) { "1" } else { "0" }
$encodedRemoteScript | ssh $HostName "base64 --decode --ignore-garbage | bash -s -- '$RemoteRoot' '$releaseName' '$remoteArchive' '$RemoteRuntimeRoot' '$RemoteEnvPath' '$ServiceName' '$ServiceUser' '$HealthUrl' '$marketHubCommit' '$quoteMuxCommit' '$quoteMuxPackagesCommit' '$PrivilegedMigrationMode' '$PrivilegedMigrationEnvPath' '$CaptureDrainTimeoutSeconds' '$CaptureDrainRetrySeconds' '$captureDrainServiceStopFlag' '$ReusePackageVenvRoot' '$remoteStockCatalogBundle' '$StockCatalogRunKey' '$stockCatalogDirtyBase64' '$archiveSha256' '$stockCatalogBundleSha256'"
if ($LASTEXITCODE -ne 0) {
    throw "远端发布失败"
}
# 服务重启后允许短暂启动窗口，健康检查固定在远端执行，避免本机解析或转发时序造成误报。
Invoke-NativeCommand -FilePath "ssh" -Arguments @($HostName, "curl -fsS --retry 20 --retry-delay 2 --retry-connrefused '$HealthUrl'")
Write-Output "部署完成: $RemoteRoot/releases/$releaseName"
