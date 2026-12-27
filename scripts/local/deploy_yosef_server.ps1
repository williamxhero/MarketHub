[CmdletBinding(DefaultParameterSetName = "Deploy", PositionalBinding = $false)]
param(
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy", Position = 0)][string]$HostName,
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy", Position = 1)][string]$RemoteRoot,
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy", Position = 2)][string]$RemoteRuntimeRoot,
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy", Position = 3)][string]$RemoteEnvPath,
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy", Position = 4)][string]$ServiceName,
    [Parameter(Mandatory = $true, ParameterSetName = "Deploy", Position = 5)][string]$HealthUrl,
    [Parameter(ParameterSetName = "Deploy", Position = 6)][string]$ServiceUser = "",
    [Parameter(ParameterSetName = "Deploy", Position = 7)]
    [Parameter(ParameterSetName = "DatedCatalogReview")]
    [string]$QuoteMuxSourceRoot = "",
    [Parameter(ParameterSetName = "Deploy", Position = 8)]
    [Parameter(ParameterSetName = "DatedCatalogReview")]
    [string]$QuoteMuxPackagesSourceRoot = "",
    [Parameter(ParameterSetName = "Deploy", Position = 9)][ValidateSet("peer", "env")][string]$PrivilegedMigrationMode = "peer",
    [Parameter(ParameterSetName = "Deploy", Position = 10)][string]$PrivilegedMigrationEnvPath = "/data/markethub/env/quotemux-futures-partial-migration.env",
    [Parameter(ParameterSetName = "Deploy", Position = 11)][string]$ReusePackageVenvRoot = "",
    [Parameter(ParameterSetName = "Deploy", Position = 12)][ValidateRange(30, 1800)][int]$CaptureDrainTimeoutSeconds = 300,
    [Parameter(ParameterSetName = "Deploy", Position = 13)][ValidateRange(1, 60)][int]$CaptureDrainRetrySeconds = 10,
    [Parameter(ParameterSetName = "Deploy")][switch]$AllowCaptureDrainServiceStop,
    [Parameter(ParameterSetName = "Deploy")][switch]$DueOwnerRecovery,
    [Parameter(ParameterSetName = "Deploy")][string]$RecoveryWslDistribution = "",
    [Parameter(ParameterSetName = "Deploy", Position = 14)][string]$StockCatalogAuthorityBundle = "",
    [Parameter(ParameterSetName = "Deploy", Position = 15)][string]$StockCatalogRunKey = "",
    [Parameter(ParameterSetName = "Deploy", Position = 16)][string[]]$StockCatalogKnownDirtyDataVersion = @(),
    [Parameter(ParameterSetName = "Deploy", Position = 17)]
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")]
    [string]$PreparedReleaseArchive = "",
    [Parameter(ParameterSetName = "Deploy", Position = 18)]
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")]
    [ValidatePattern('^[0-9a-f]{64}$')][string]$PreparedReleaseArchiveSha256 = "",
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")][switch]$ReviewDatedStockCatalogRelease,
    [Parameter(ParameterSetName = "DatedCatalogReview")][switch]$FormalDatedRecovery,
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")]
    [ValidatePattern('^[0-9]{4}-[0-9]{2}-[0-9]{2}$')][string]$DatedCatalogTargetTradeDate,
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")][string]$DatedCatalogApproval,
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")]
    [ValidatePattern('^[0-9a-f]{64}$')][string]$DatedCatalogApprovalSha256,
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")][string]$DatedCatalogEvidenceRoot,
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")][string]$DatedCatalogReleaseReceipt,
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")][string]$DatedCatalogRuntimeReplay,
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")][string]$DatedCatalogReleaseApproval,
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")]
    [ValidatePattern('^[0-9a-f]{64}$')][string]$DatedCatalogReleaseApprovalSha256,
    [Parameter(Mandatory = $true, ParameterSetName = "DatedCatalogReview")][string]$DatedCatalogOrdinaryFactsReview
)

$ErrorActionPreference = "Stop"

# Accept either a systemd unit name or a bare service name in Deploy mode.
# All remote command sites append `.service`, so normalize the optional suffix once.
if ($PSCmdlet.ParameterSetName -eq "Deploy") {
    $ServiceName = [regex]::Replace($ServiceName.Trim(), '\.service$', '', [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
    if ([string]::IsNullOrWhiteSpace($ServiceName)) {
        throw "ServiceName must not be empty"
    }
}

if ($RecoveryWslDistribution -and -not $DueOwnerRecovery) {
    throw "RecoveryWslDistribution requires explicit -DueOwnerRecovery"
}
if ($DueOwnerRecovery) {
    foreach ($key in @("AllowCaptureDrainServiceStop", "ReusePackageVenvRoot", "PrivilegedMigrationMode",
            "PrivilegedMigrationEnvPath", "StockCatalogAuthorityBundle", "StockCatalogRunKey",
            "StockCatalogKnownDirtyDataVersion", "CaptureDrainTimeoutSeconds", "CaptureDrainRetrySeconds")) {
        if ($PSBoundParameters.ContainsKey($key)) { throw "Recovery does not accept -$key" }
    }
}

if (-not [string]::IsNullOrEmpty($StockCatalogAuthorityBundle)) {
    throw "StockCatalogAuthorityBundle is retired. Use independently approved Shanghai/Shenzhen stock catalog V2 evidence."
}

function Invoke-NativeCommand {
    param([Parameter(Mandatory = $true)][string]$FilePath, [Parameter(Mandatory = $true)][string[]]$Arguments)

    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "命令执行失败: $FilePath $($Arguments -join ' ')"
    }
}

function Get-PinnedCommit {
    param(
        [Parameter(Mandatory = $true)][string]$RepositoryPath,
        [string[]]$GitOptions = @(),
        [string]$PinnedCommit = ""
    )

    $status = & git @GitOptions -C $RepositoryPath status --porcelain=v1
    if ($GitOptions.Count -gt 0 -and $LASTEXITCODE -ne 0) {
        throw "Dated release review could not verify Git status: $RepositoryPath"
    }
    $trackedChanges = @($status | Where-Object { $_ -notmatch '^\?\?' })
    if ($trackedChanges.Count -ne 0) {
        throw "部署输入仓库不能有已跟踪的未提交改动: $RepositoryPath"
    }
    if ($PinnedCommit) {
        if ($PinnedCommit -notmatch '^[0-9a-f]{40}$') { throw "Invalid explicit deployment commit: $PinnedCommit" }
        & git @GitOptions -C $RepositoryPath cat-file -e "$PinnedCommit^{commit}"
        if ($LASTEXITCODE -ne 0) { throw "Pinned deployment commit is not available locally: $PinnedCommit" }
        return $PinnedCommit
    }
    $commit = ((& git @GitOptions -C $RepositoryPath rev-parse HEAD) -replace "`0", "").Trim()
    if ($LASTEXITCODE -ne 0 -or $commit -notmatch '^[0-9a-f]{40}$') {
        throw "无法固定部署输入 commit: $RepositoryPath"
    }
    return $commit
}

function Clear-RemoteUpload {
    param([string[]]$Paths)

    $uploadPaths = @($Paths | Where-Object { $_ } | ForEach-Object { "'$_'" })
    if ($uploadPaths.Count -eq 0) { return }
    try {
        Invoke-NativeCommand -FilePath "ssh" -Arguments @(
            $HostName, ("rm -f -- " + ($uploadPaths -join " "))
        )
    }
    catch {
        Write-Warning "Could not remove deployment uploads on ${HostName}: $($uploadPaths -join ', ')"
    }
}

function ConvertTo-ShellArgument {
    param([AllowEmptyString()][string]$Value)

    # Keep literal double quotes out of the command passed to Windows OpenSSH.
    $escaped = $Value.Replace('\', '\\').Replace("'", "\'").Replace('"', '\042')
    return '$' + "'" + $escaped + "'"
}

function Get-LocalDatedReviewPath {
    param([string]$Path, [switch]$Directory)

    $provider = $null
    $drive = $null
    $fullPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
        $Path, [ref]$provider, [ref]$drive
    )
    $root = [System.IO.Path]::GetPathRoot($fullPath)
    if ($provider.Name -ne "FileSystem" -or $root -notmatch '^[A-Za-z]:[\\/]$' -or
        $fullPath.Substring($root.Length).Contains(':') -or
        [System.IO.DriveInfo]::new($root).DriveType -notin @('Removable', 'Fixed', 'CDRom', 'Ram')) {
        throw "Dated release review requires a local filesystem path"
    }
    # Check parents before accessing descendants that could resolve through a link.
    $components = [System.Collections.Generic.Stack[string]]::new()
    for ($part = $fullPath; $part; $part = [System.IO.Path]::GetDirectoryName($part)) {
        $components.Push($part)
    }
    foreach ($part in $components) {
        $attributes = [System.IO.File]::GetAttributes($part)
        if ($attributes -band [System.IO.FileAttributes]::ReparsePoint) {
            throw "Dated release review rejects linked input paths: $part"
        }
    }
    if ([bool]($attributes -band [System.IO.FileAttributes]::Directory) -ne [bool]$Directory) {
        throw "Dated release review input has an unexpected file type: $fullPath"
    }
    return $fullPath
}

$isDatedReview = $PSCmdlet.ParameterSetName -eq "DatedCatalogReview"
if ($isDatedReview -and -not $ReviewDatedStockCatalogRelease) {
    throw "ReviewDatedStockCatalogRelease must be enabled in the dated review mode"
}

$marketHubRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$workspaceRoot = Split-Path $marketHubRoot -Parent
$quoteMuxRoot = if ([string]::IsNullOrWhiteSpace($QuoteMuxSourceRoot)) { Join-Path $workspaceRoot "QuoteMux" } else { $QuoteMuxSourceRoot }
$quoteMuxPackagesRoot = if ([string]::IsNullOrWhiteSpace($QuoteMuxPackagesSourceRoot)) { Join-Path $workspaceRoot "QuoteMux_Packages" } else { $QuoteMuxPackagesSourceRoot }
if ($isDatedReview) {
    $marketHubRoot = Get-LocalDatedReviewPath $marketHubRoot -Directory
    $quoteMuxRoot = Get-LocalDatedReviewPath $quoteMuxRoot -Directory
    $quoteMuxPackagesRoot = Get-LocalDatedReviewPath $quoteMuxPackagesRoot -Directory
}
else {
    $quoteMuxRoot = (Resolve-Path -LiteralPath $quoteMuxRoot).Path
    $quoteMuxPackagesRoot = (Resolve-Path -LiteralPath $quoteMuxPackagesRoot).Path
}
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
$preparedArchivePath = ""
if ($isDatedReview) {
    $preparedArchivePath = Get-LocalDatedReviewPath $PreparedReleaseArchive
    $PreparedReleaseArchiveSha256 = $PreparedReleaseArchiveSha256.ToLowerInvariant()
    $datedReviewPaths = [ordered]@{
        "--approval" = Get-LocalDatedReviewPath $DatedCatalogApproval
        "--evidence-root" = Get-LocalDatedReviewPath $DatedCatalogEvidenceRoot -Directory
        "--release-receipt" = Get-LocalDatedReviewPath $DatedCatalogReleaseReceipt
        "--runtime-replay" = Get-LocalDatedReviewPath $DatedCatalogRuntimeReplay
        "--release-approval" = Get-LocalDatedReviewPath $DatedCatalogReleaseApproval
        "--ordinary-facts-review" = Get-LocalDatedReviewPath $DatedCatalogOrdinaryFactsReview
    }
    $datedEvidenceSuffix = 'json|evidence'
    if ($DatedCatalogTargetTradeDate -ceq '2026-11-19') {
        $datedEvidenceSuffix += '|raw'
    }
    foreach ($item in Get-ChildItem -LiteralPath $datedReviewPaths["--evidence-root"] -Force) {
        if ($item.Name -match "^[0-9a-f]{64}\.($datedEvidenceSuffix)$" -and
            ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
            throw "Dated release review rejects linked catalog evidence: $($item.Name)"
        }
    }
}
elseif ($PreparedReleaseArchive -or $PreparedReleaseArchiveSha256) {
    if (-not $PreparedReleaseArchive -or -not $PreparedReleaseArchiveSha256) {
        throw "PreparedReleaseArchive and PreparedReleaseArchiveSha256 are required together"
    }
    $preparedArchivePath = (Resolve-Path -LiteralPath $PreparedReleaseArchive).Path
    if (-not (Test-Path -LiteralPath $preparedArchivePath -PathType Leaf)) {
        throw "Prepared release archive must be a file"
    }
    $PreparedReleaseArchiveSha256 = $PreparedReleaseArchiveSha256.ToLowerInvariant()
}

$activeRecoveryPackageCommit = ""
if ($DueOwnerRecovery) {
    if ($RemoteRoot -notmatch '^/[A-Za-z0-9._/-]+$') {
        throw "Recovery requires a canonical application path for active release pin readback"
    }
    $activeInputsPath = "$RemoteRoot/current/release-inputs.json"
    if ($RecoveryWslDistribution) {
        $activeInputsText = & wsl.exe -d $RecoveryWslDistribution --exec /bin/cat $activeInputsPath
        if ($LASTEXITCODE -ne 0) { throw "Could not read active WSL release inputs" }
    }
    else {
        $activeInputsCommand = "cat -- '$activeInputsPath'"
        $activeInputsText = & ssh $HostName $activeInputsCommand
        if ($LASTEXITCODE -ne 0) { throw "Could not read active remote release inputs" }
    }
    try { $activeInputs = ($activeInputsText -join "`n") | ConvertFrom-Json }
    catch { throw "Active release inputs are not valid JSON" }
    $activeRecoveryPackageCommit = [string]$activeInputs.quote_mux_packages_commit
    if ($activeRecoveryPackageCommit -notmatch '^[0-9a-f]{40}$') {
        throw "Active release does not contain a valid QuoteMux_Packages pin"
    }
}

$releaseName = "deploy_$(Get-Date -Format 'yyyyMMdd_HHmmss')_$([guid]::NewGuid().ToString('N'))"
$temporaryRoot = [System.IO.Path]::GetTempPath()
if ($isDatedReview) {
    $temporaryRoot = Get-LocalDatedReviewPath $temporaryRoot -Directory
}
elseif ($preparedArchivePath) {
    $temporaryRoot = Split-Path -LiteralPath $preparedArchivePath
}
$gitReviewOptions = @()
if ($isDatedReview -or $DueOwnerRecovery) {
    # Use actual local commit objects. Git otherwise accepts replacement refs and
    # can fetch missing promisor objects even during a read-only archive operation.
    $gitReviewOptions = @("--no-lazy-fetch", "--no-replace-objects", "--no-optional-locks", "-c", "core.fsmonitor=false")
}
$marketHubCommit = Get-PinnedCommit $marketHubRoot -GitOptions $gitReviewOptions
$quoteMuxCommit = Get-PinnedCommit $quoteMuxRoot -GitOptions $gitReviewOptions
$quoteMuxPackagesCommit = if ($activeRecoveryPackageCommit) {
    Get-PinnedCommit $quoteMuxPackagesRoot -GitOptions $gitReviewOptions -PinnedCommit $activeRecoveryPackageCommit
} else {
    Get-PinnedCommit $quoteMuxPackagesRoot -GitOptions $gitReviewOptions
}
$stagingRoot = Join-Path $temporaryRoot "$releaseName-source-$([guid]::NewGuid().ToString('N'))"
$stagingRoot = (New-Item -ItemType Directory -Path $stagingRoot -ErrorAction Stop).FullName
$archiveSnapshotPath = ""
$archiveSnapshotStream = $null
$bundleSnapshotStream = $null
$stagedCatalogBundle = ""
$snapshotReady = $false
$referenceArchive = Join-Path $stagingRoot "pinned-release.tgz"
$archivePath = $referenceArchive
try {
    foreach ($source in @(
        @{ Path = $marketHubRoot; Commit = $marketHubCommit; Name = "MarketHub" },
        @{ Path = $quoteMuxRoot; Commit = $quoteMuxCommit; Name = "QuoteMux" },
        @{ Path = $quoteMuxPackagesRoot; Commit = $quoteMuxPackagesCommit; Name = "QuoteMux_Packages" }
    )) {
        $sourceArchive = Join-Path $stagingRoot ("$($source.Name).tar")
        if ($DueOwnerRecovery) {
            $links = & git @gitReviewOptions -C $source.Path ls-tree -r $source.Commit |
                Where-Object { $_ -match '^(120000|160000) ' }
            if ($LASTEXITCODE -ne 0 -or $links) { throw "Recovery requires link-free Git trees: $($source.Name)" }
        }
        Invoke-NativeCommand -FilePath "git" -Arguments ($gitReviewOptions + @(
            "-C", $source.Path, "-c", "core.autocrlf=false", "-c", "core.eol=lf", "archive", "--format=tar",
            "--prefix=$($source.Name)/", "--output=$sourceArchive", $source.Commit
        ))
        Invoke-NativeCommand -FilePath "tar.exe" -Arguments @("-xf", $sourceArchive, "-C", $stagingRoot)
        Microsoft.PowerShell.Management\Remove-Item -LiteralPath $sourceArchive -Force
    }
    Invoke-NativeCommand -FilePath "tar.exe" -Arguments @(
        "-czf", $referenceArchive,
        "--exclude=.git", "--exclude=.pytest_cache", "--exclude=__pycache__",
        "--exclude=.venv", "--exclude=.api-venv.*", "--exclude=build", "--exclude=*.egg-info", "--exclude=quotemux_packages.egg-info",
        "--exclude=runtime", "--exclude=.runtime", "--exclude=.tmp", "--exclude=scratch", "--exclude=tests",
        "-C", $stagingRoot, "MarketHub", "QuoteMux", "QuoteMux_Packages"
    )
    if ($preparedArchivePath) {
        $archiveSnapshotPath = Join-Path $stagingRoot "prepared-release-snapshot.tgz"
        $archiveSnapshotStream = [System.IO.File]::Open(
            $archiveSnapshotPath,
            [System.IO.FileMode]::CreateNew,
            [System.IO.FileAccess]::ReadWrite,
            [System.IO.FileShare]::None
        )
        $sourceStream = [System.IO.File]::Open(
            $preparedArchivePath,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::Read
        )
        try {
            $sourceStream.CopyTo($archiveSnapshotStream)
            $archiveSnapshotStream.Flush($true)
        }
        finally {
            $sourceStream.Dispose()
        }
        $archiveSnapshotStream.Dispose()
        $archiveSnapshotStream = [System.IO.File]::Open(
            $archiveSnapshotPath,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::Read
        )
        if ((Get-FileHash -LiteralPath $archiveSnapshotPath -Algorithm SHA256).Hash -ne $PreparedReleaseArchiveSha256) {
            throw "Prepared release archive SHA-256 differs from the approved digest"
        }
        Invoke-NativeCommand -FilePath "python" -Arguments @(
            "-I", "-B", (Join-Path $stagingRoot "MarketHub/scripts/local/verify_release_archive.py"),
            $referenceArchive, $archiveSnapshotPath
        )
        $archivePath = $archiveSnapshotPath
    }
    if ($DueOwnerRecovery) {
        # Any prepared input has already been compared to the pinned trees.
        # Bind the three commit IDs into the recovery-only transport archive.
        $releaseInputs = [ordered]@{
            market_hub_commit = $marketHubCommit
            quote_mux_commit = $quoteMuxCommit
            quote_mux_packages_commit = $quoteMuxPackagesCommit
        }
        [System.IO.File]::WriteAllText(
            (Join-Path $stagingRoot "release-inputs.json"),
            (ConvertTo-Json -Compress -InputObject $releaseInputs),
            [System.Text.UTF8Encoding]::new($false)
        )
        $archivePath = Join-Path $stagingRoot "owner-recovery.tgz"
        Invoke-NativeCommand -FilePath "tar.exe" -Arguments @(
            "-czf", $archivePath,
            "--exclude=.git", "--exclude=.pytest_cache", "--exclude=__pycache__",
            "--exclude=.venv", "--exclude=.api-venv.*", "--exclude=build", "--exclude=*.egg-info",
            "--exclude=runtime", "--exclude=.runtime", "--exclude=.tmp", "--exclude=scratch", "--exclude=tests",
            "-C", $stagingRoot, "MarketHub", "QuoteMux", "QuoteMux_Packages", "release-inputs.json"
        )
        $recoveryDigest = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash.ToLowerInvariant()
        $installer = Join-Path $stagingRoot "MarketHub/migrations/storage_v2_20260823/install_release_linux.sh"
        $recoveryScript = [System.IO.File]::ReadAllText($installer).Replace("`r", "")
        if (-not $recoveryScript.Contains('--due-owner-recovery')) { throw "Pinned installer lacks restricted recovery readback mode" }
    }
    if ($stockCatalogBundlePath) {
        $stagedCatalogBundle = Join-Path $stagingRoot "stock-catalog-authority.json"
        [System.IO.File]::Copy($stockCatalogBundlePath, $stagedCatalogBundle)
        $bundleSnapshotStream = [System.IO.File]::Open(
            $stagedCatalogBundle,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::Read
        )
        $releaseInputs = [ordered]@{
            market_hub_commit = $marketHubCommit
            quote_mux_commit = $quoteMuxCommit
            quote_mux_packages_commit = $quoteMuxPackagesCommit
        }
        [System.IO.File]::WriteAllText(
            (Join-Path $stagingRoot "release-inputs.json"),
            (ConvertTo-Json -Compress -InputObject $releaseInputs),
            [System.Text.UTF8Encoding]::new($false)
        )
        Invoke-NativeCommand -FilePath "python" -Arguments @(
            "-I", "-B", (Join-Path $stagingRoot "MarketHub/scripts/local/verify_release_archive.py"),
            "--check-stock-catalog-release",
            (Join-Path $stagingRoot "MarketHub/migrations/stock_catalog_recovery_v1_20260910/release_migration.py"),
            $stagedCatalogBundle, $marketHubCommit, $quoteMuxCommit, $quoteMuxPackagesCommit,
            $archivePath
        )
    }
    if ($isDatedReview) {
        $reviewProfile = if ($FormalDatedRecovery) { "--review-formal-dated-recovery" } else { "--review-dated-rehearsal" }
        $reviewArgs = @(
            "-I", "-B", (Join-Path $stagingRoot "MarketHub/migrations/stock_catalog_authority_v2/lifecycle_review.py"),
            $reviewProfile, "--target-trade-date", $DatedCatalogTargetTradeDate,
            "--approval-sha256", $DatedCatalogApprovalSha256.ToLowerInvariant(),
            "--release-approval-sha256", $DatedCatalogReleaseApprovalSha256.ToLowerInvariant(),
            "--release-archive", $archivePath
        )
        foreach ($argument in $datedReviewPaths.GetEnumerator()) {
            $reviewArgs += @($argument.Key, $argument.Value)
        }
        $reviewOutput = & python @reviewArgs
        $reviewExit = $LASTEXITCODE
        $reviewJson = $reviewOutput -join "`n"
        $review = $reviewJson | ConvertFrom-Json
        if ($reviewExit -ne 0 -or $review.decision -cne "evidence-verified" -or
            $review.production_admission -ne $false -or -not $review.ordinary_facts_review) {
            $reasons = $review.blockers | ForEach-Object { $_.reason }
            throw "Dated stock catalog release review rejected: $($reasons -join '; ')"
        }
        $catalogOriginalsSha256 = $null
        if ($DatedCatalogTargetTradeDate -eq "2026-11-19") {
            $sourceProvenance = $review.source_provenance
            if (
                $sourceProvenance.format -cne "markethub-catalog-originals-review-v1" -or
                $sourceProvenance.sha256 -cnotmatch '^[0-9a-f]{64}$'
            ) {
                throw "Dated stock catalog release review is missing verified originals provenance"
            }
            $catalogOriginalsSha256 = $sourceProvenance.sha256
        }
        $approvedRelease = $review.release
        $releaseInputs = [ordered]@{
            market_hub_commit = $marketHubCommit
            quote_mux_commit = $quoteMuxCommit
            quote_mux_packages_commit = $quoteMuxPackagesCommit
        }
        foreach ($inputCommit in $releaseInputs.GetEnumerator()) {
            if ($approvedRelease.release_inputs.($inputCommit.Key) -cne $inputCommit.Value) {
                throw "Dated release approval differs from the pinned Git commit: $($inputCommit.Key)"
            }
        }
        if ($FormalDatedRecovery -and (
            $review.formal_dated_recovery_reviewed -isnot [bool] -or -not $review.formal_dated_recovery_reviewed -or
            $review.production_admission -isnot [bool] -or
            $approvedRelease.ordinary_recovery_sha256 -cnotmatch '^[0-9a-f]{64}$' -or
            $approvedRelease.ordinary_adjustment_basis_sha256 -cnotmatch '^[0-9a-f]{64}$'
        )) {
            throw "Dated stock catalog release review is missing formal recovery evidence"
        }
    }
    else {
        $snapshotReady = $true
    }
}
finally {
    if (-not $snapshotReady) {
        if ($null -ne $bundleSnapshotStream) {
            $bundleSnapshotStream.Dispose()
        }
        if ($null -ne $archiveSnapshotStream) {
            $archiveSnapshotStream.Dispose()
            $archiveSnapshotStream = $null
        }
        Microsoft.PowerShell.Management\Remove-Item -LiteralPath $stagingRoot -Recurse -Force
    }
}

if ($isDatedReview) {
    if ($FormalDatedRecovery) {
        # Recovery checks the review itself. Keep the verifier's JSON intact.
        $reviewJson
        return
    }
    $datedReviewReceipt = [ordered]@{
        format = "markethub-dated-stock-catalog-release-review-v1"
        decision = "dated-release-verified"
        target_trade_date = $review.target_trade_date
        cutoff = $review.cutoff
        archive_sha256 = $approvedRelease.archive_sha256
        approval_sha256 = $review.approval_sha256
        release_approval_sha256 = $approvedRelease.release_approval_sha256
        release_receipt_sha256 = $approvedRelease.release_receipt_sha256
        runtime_replay_sha256 = $approvedRelease.runtime_replay_sha256
        ordinary_facts_review_sha256 = $approvedRelease.ordinary_facts_review_sha256
        release_inputs = $releaseInputs
        membership_sha256 = $review.membership_sha256
        roster_sha256 = $review.ordinary_facts_review.roster_sha256
        markets = [ordered]@{
            SHSE = $review.markets.SHSE.counts
            SZSE = $review.markets.SZSE.counts
        }
        scope_counts = $review.ordinary_facts_review.scope_counts
        unpriced_listed_security_count = @($review.ordinary_facts_review.unpriced_listed_securities).Count
        production_admission = $false
    }
    if ($catalogOriginalsSha256) {
        $datedReviewReceipt["catalog_source_provenance_sha256"] = $catalogOriginalsSha256
    }
    $datedReviewReceipt | ConvertTo-Json -Depth 4 -Compress
    return
}

$remoteArchive = ""
$remoteStockCatalogBundle = ""
try {
    if ($RecoveryWslDistribution) {
        if (-not $ServiceUser -or $archivePath -notmatch '^[A-Za-z]:\\') {
            throw "WSL recovery requires a service account and a local archive"
        }
        $archiveLinux = "/mnt/" + $archivePath.Substring(0, 1).ToLowerInvariant() + $archivePath.Substring(2).Replace("\", "/")
        $recoveryArguments = @($archiveLinux, $releaseName, $RemoteRoot, $RemoteRuntimeRoot, $RemoteEnvPath,
            $ServiceName, $HealthUrl, $recoveryDigest, $ServiceUser, $marketHubCommit, $quoteMuxCommit, $quoteMuxPackagesCommit)
        $wslLauncher = 'script=$(base64 --decode --ignore-garbage) && exec /bin/bash -p -c "$script" _ --due-owner-recovery "$@"'
        [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($recoveryScript)) |
            wsl.exe -d $RecoveryWslDistribution -u root --exec /bin/bash -p -c $wslLauncher _ @recoveryArguments
        if ($LASTEXITCODE -ne 0) { throw "WSL failed-owner readback failed" }
        Microsoft.PowerShell.Management\Remove-Item -LiteralPath $stagingRoot -Recurse -Force
        return
    }
    if ([string]::IsNullOrWhiteSpace($ServiceUser)) {
        $ServiceUser = (& ssh $HostName "id -un") -replace "`0", ""
        $ServiceUser = $ServiceUser.Trim()
    }
    if ([string]::IsNullOrWhiteSpace($ServiceUser)) { throw "无法确定远端 MarketHub 服务用户" }

    $remoteArchive = "/tmp/$releaseName.tgz"
    Invoke-NativeCommand -FilePath "scp" -Arguments @($archivePath, ($HostName + ':' + $remoteArchive))
    if ($DueOwnerRecovery) {
        $recoveryArguments = @($remoteArchive, $releaseName, $RemoteRoot, $RemoteRuntimeRoot, $RemoteEnvPath,
            $ServiceName, $HealthUrl, $recoveryDigest, $ServiceUser, $marketHubCommit, $quoteMuxCommit, $quoteMuxPackagesCommit)
        $remoteArguments = $recoveryArguments | ForEach-Object { ConvertTo-ShellArgument $_ }
        $pipeline = 'script=$(base64 --decode --ignore-garbage) && exec sudo -n bash -p -c "$script" _ --due-owner-recovery ' + ($remoteArguments -join ' ')
        $launcher = "bash -o pipefail -c '" + $pipeline.Replace("'", "'\''") + "'"
        [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($recoveryScript)) | ssh $HostName $launcher
        if ($LASTEXITCODE -ne 0) { throw "Remote failed-owner readback failed" }
        Clear-RemoteUpload @($remoteArchive)
        Microsoft.PowerShell.Management\Remove-Item -LiteralPath $stagingRoot -Recurse -Force
        return
    }
    if ($stagedCatalogBundle) {
        $remoteStockCatalogBundle = "/tmp/$releaseName-stock-catalog-authority.json"
        Invoke-NativeCommand -FilePath "scp" -Arguments @($stagedCatalogBundle, ($HostName + ':' + $remoteStockCatalogBundle))
    }
}
catch {
    Clear-RemoteUpload @($remoteArchive, $remoteStockCatalogBundle)
    throw
}
finally {
    try {
        if ($null -ne $bundleSnapshotStream) {
            $bundleSnapshotStream.Dispose()
        }
        if ($null -ne $archiveSnapshotStream) {
            $archiveSnapshotStream.Dispose()
        }
        if (Test-Path -LiteralPath $stagingRoot -PathType Container) {
            Microsoft.PowerShell.Management\Remove-Item -LiteralPath $stagingRoot -Recurse -Force
        }
    }
    catch {
        Clear-RemoteUpload @($remoteArchive, $remoteStockCatalogBundle)
        throw
    }
}
$stockCatalogDirtyJson = ConvertTo-Json -Compress -InputObject @($StockCatalogKnownDirtyDataVersion)
$stockCatalogDirtyBase64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($stockCatalogDirtyJson))

$remoteScript = @'
set -euo pipefail
remote_root="$1"
release_name="$2"
remote_archive="$3"
archive_for_extraction="$remote_archive"
prepared_archive_snapshot=""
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
prepared_archive_sha256="${21:-}"
if [ -n "$stock_catalog_bundle" ]; then
  echo "Stock catalog authority V1 is retired. Use independently approved Shanghai/Shenzhen stock catalog V2 evidence." >&2
  exit 20
fi
cleanup_upload_files() {
  local status=0
  rm -f -- "$remote_archive" || status=1
  if [ -n "$prepared_archive_snapshot" ]; then rm -f -- "$prepared_archive_snapshot" || status=1; fi
  if [ -n "$stock_catalog_bundle" ]; then rm -f -- "$stock_catalog_bundle" || status=1; fi
  return "$status"
}
trap 'cleanup_upload_files || true' EXIT
if [ -n "$prepared_archive_sha256" ]; then
  prepared_archive_snapshot="$(mktemp "/tmp/${release_name}.prepared-release.XXXXXX")"
  cp -- "$remote_archive" "$prepared_archive_snapshot"
  chmod 0600 "$prepared_archive_snapshot"
  actual_archive_sha256="$(sha256sum < "$prepared_archive_snapshot")"
  if [ "${actual_archive_sha256%% *}" != "$prepared_archive_sha256" ]; then
    echo "uploaded prepared release archive SHA-256 mismatch" >&2
    exit 65
  fi
  archive_for_extraction="$prepared_archive_snapshot"
fi
reader_env_path="$(dirname "$env_path")/quotemux-public-reader.env"
publisher_env_path="$(dirname "$env_path")/quotemux-futures-partial-publisher.env"
release_root="$remote_root/releases/$release_name"
package_venv_root="$runtime_root/package_venvs/$release_name"
if [ -n "$reuse_package_venv_root" ]; then
  if ! test -d "$reuse_package_venv_root"; then
    echo "requested reusable package venv root does not exist: $reuse_package_venv_root" >&2
    exit 64
  fi
  package_venv_root="$reuse_package_venv_root"
fi
check_reused_provider_root() {
  python3 -I -S - "$package_venv_root" "$service_name.service" "$1" <<'PY'
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import stat
import subprocess
import sys

root, service, rollback_file = sys.argv[1:]
names = {"QUOTEMUX_PACKAGE_VENV_ROOT", "QUOTEMUX_RUNTIME_ROOT", "HOME"}
manager = "org.freedesktop.systemd1"


def bus(*arguments):
    output = subprocess.check_output(["busctl", "--system", "--json=short", *arguments], stderr=subprocess.DEVNULL)
    return [json.loads(line)["data"] for line in output.splitlines()]


def directory(path, *, must_exist=False):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"provider root must be an absolute directory: {path}")
    try:
        path.lstat()
    except FileNotFoundError:
        if must_exist:
            raise
        return directory(path.parent) / path.name
    resolved = path.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"provider root is not a directory: {path}")
    return resolved


def provider_root(environment, user_home):
    if root := environment.get("QUOTEMUX_PACKAGE_VENV_ROOT"):
        return directory(root)
    if runtime := environment.get("QUOTEMUX_RUNTIME_ROOT"):
        return directory(Path(runtime) / "package_venvs")
    return directory(Path(environment.get("HOME", user_home)) / ".quotemux/runtime/package_venvs")


def overlaps(left, right):
    return left == right or left in right.parents or right in left.parents


def system_interpreter(path):
    if path.parent not in (Path("/usr/bin"), Path("/usr/local/bin")) or not re.fullmatch(
        r"python(?:[0-9]+(?:\.[0-9]+)?)?", path.name
    ):
        return False
    info = path.stat()
    return stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022


def inspect_tree(root, other_roots, candidate_entries=None):
    inventory = {}
    directories = set()
    pending = []

    def record(path, info):
        identity = (info.st_dev, info.st_ino)
        if candidate_entries is None:
            inventory.setdefault(identity, path)
        elif identity in candidate_entries:
            raise ValueError(f"provider environment entry is shared with {path}: {candidate_entries[identity]}")
        if stat.S_ISDIR(info.st_mode):
            if identity in directories:
                raise ValueError(f"provider environment directory is mounted more than once: {path}")
            directories.add(identity)
            pending.append(path)

    try:
        initial = root.stat()
    except FileNotFoundError:
        return inventory  # A resolved legacy root may not exist yet.
    if not stat.S_ISDIR(initial.st_mode):
        raise ValueError(f"provider root is not a directory: {root}")
    # A bind mount shares a device/inode without changing the path or link count.
    record(root, initial)
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_symlink():
                    target = Path(entry.path).resolve(strict=True)
                    if any(overlaps(target, other) for other in other_roots):
                        raise ValueError(f"provider environment link overlaps another provider root: {entry.path}")
                    if root not in target.parents and target != root:
                        # A normal venv can link to its system interpreter. A
                        # link to any other outside file or subtree can share
                        # writes with an otherwise disjoint provider root.
                        if not system_interpreter(target):
                            raise ValueError(f"provider environment link leaves its root: {entry.path}")
                        identity = target.stat()
                        if candidate_entries is not None and (identity.st_dev, identity.st_ino) in candidate_entries:
                            raise ValueError(f"provider environment interpreter shares a candidate file: {entry.path}")
                else:
                    record(entry.path, entry.stat(follow_symlinks=False))
    return inventory


def env_assignments(entries):
    settings = {}
    for entry in entries:
        key, _, value = entry.partition("=")
        if key in names:
            settings[key] = value
    return settings


def env_file(path, optional):
    if not Path(path).is_absolute() or any(character in path for character in "*?["):
        raise ValueError(f"cannot establish the previous service environment file: {path}")
    try:
        lines = Path(path).read_bytes().decode("utf-8").split("\n")
    except FileNotFoundError:
        if optional:
            return {}
        raise
    settings = {}
    for line in lines:
        if not (line := line.strip(" \t\r")) or line.startswith(("#", ";")):
            continue
        key, sep, value = line.partition("=")
        if not sep or value.endswith("\\"):
            raise ValueError(f"cannot determine provider settings in {path}")
        key, value = key.strip(" \t\r"), value.strip(" \t\r")
        if key not in names:
            shlex.split(value)  # Reject unterminated quotes on the preceding line.
            continue
        # Use only literals whose systemd interpretation is unambiguous.
        # Python shlex preserves some escapes that EnvironmentFile removes.
        if value[:1] in {"'", '"'}:
            if len(value) < 2 or value[-1] != value[0] or value[0] in value[1:-1] or "\\" in value:
                raise ValueError(f"cannot determine {key} in {path}")
            value = value[1:-1]
        elif any(character in value for character in "\\\"'"):
            raise ValueError(f"cannot determine {key} in {path}")
        settings[key] = value
    return settings


try:
    candidate = directory(root, must_exist=True)
    (unit,) = bus("call", manager, "/org/freedesktop/systemd1", manager + ".Manager", "GetUnit", "s", service)[0]
    properties = ("get-property", manager, unit, manager + ".Service")
    pid, user, configured, files, passed, unset = bus(
        *properties, "MainPID", "User", "Environment", "EnvironmentFiles", "PassEnvironment", "UnsetEnvironment"
    )
    if not isinstance(pid, int) or pid <= 1 or names.intersection(passed):
        raise ValueError("cannot establish the previous service provider environment")
    (needs_reload,) = bus("get-property", manager, unit, manager + ".Unit", "NeedDaemonReload")
    if needs_reload is not False:
        raise ValueError("previous service configuration needs daemon-reload")
    user_home = (pwd.getpwuid(int(user)) if user.isdecimal() else pwd.getpwnam(user or "root")).pw_dir
    proc_env = Path(f"/proc/{pid}/environ")
    try:
        active_bytes = proc_env.read_bytes()
    except PermissionError:
        active_bytes = subprocess.check_output(["sudo", "-n", "cat", "--", str(proc_env)], stderr=subprocess.DEVNULL)
    active = env_assignments(os.fsdecode(active_bytes).split("\0"))
    if not active_bytes or bus(*properties, "MainPID") != [pid]:
        raise ValueError("previous service process changed during provider environment review")
    previous_file = env_file(rollback_file, False)
    rollback = env_assignments(configured)
    for path, optional in files:
        rollback.update(env_file(path, optional))
    for assignment in unset:
        key, sep, value = assignment.partition("=")
        if not sep or rollback.get(key) == value:
            rollback.pop(key, None)
    protected = {provider_root(active, user_home), provider_root(rollback, user_home)}
    if previous_file.get("QUOTEMUX_PACKAGE_VENV_ROOT") or previous_file.get("QUOTEMUX_RUNTIME_ROOT"):
        protected.add(provider_root(previous_file, user_home))
    for previous in protected:
        if overlaps(candidate, previous):
            raise ValueError(f"reusable provider root overlaps a previous provider root: {previous}")
    candidate_entries = inspect_tree(candidate, protected)
    for previous in protected:
        inspect_tree(previous, (candidate,), candidate_entries)
except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
    print(f"cannot reuse provider environment: {exc}", file=sys.stderr)
    raise SystemExit(75)
print(candidate)
PY
}
check_due_owner() {
  # Only ENOENT means absent. Shell -e also returns false for EACCES/ELOOP.
  python3 -I -S - "$runtime_root" "$remote_root" "$env_path" "$package_venv_root" "$global_lock_path" "$maintenance_lock_path" \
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
        if (path in locks + owners and value == resolve(env)) or any(value == resolve(d) or value.startswith(resolve(d) + "/") for d in mutable):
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

# Source in isolation so deployment arguments, PATH and release settings are
# unchanged. The daily wrapper resolves RUNTIME_ROOT before reading this file.
read_cutover_paths() {
  if [[ -e "$env_path" || -L "$env_path" ]]; then
    [[ -f "$env_path" && -r "$env_path" ]] || { echo "unreadable deployment environment" >&2; exit 64; }
    . "$env_path" >&2
    : "${MARKETHUB_RUNTIME_ROOT:?MARKETHUB_RUNTIME_ROOT must be set in the deployment environment}"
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
  for path in "$global_lock_path" "$maintenance_lock_path"; do
    if [[ "$path" != /* || "$path" == */ || -L "$path" || "$path" -ef "$env_path" ||
          ( -e "$path" && ! -f "$path" ) ]]; then
      echo "invalid cutover lock path: $path" >&2
      exit 64
    fi
    # Open without truncating either lock.
    mkdir -p -- "$(dirname "$path")"
  done
  exec 9>>"$global_lock_path"
  flock -nx 9 || { echo "unable to acquire global update lock" >&2; exit 75; }
  exec 8>>"$maintenance_lock_path"
  flock -nx 8 || { echo "unable to acquire stock-bar maintenance writer lock" >&2; exit 75; }
  verify_cutover_locks
}

test -f "$env_path"
acquire_cutover_locks
backup_root="$(mktemp -d /tmp/markethub-deploy.XXXXXXXXXX)"
readonly backup_root
trap 'rm -rf -- "$backup_root"' EXIT
# The parent holds both locks through EXIT rollback. Do not pass either
# descriptor to installers, services or their descendants.
(
trap 'cleanup_upload_files || true' EXIT
[[ -L "$remote_root/current" && -d "$remote_root/current" ]] || {
  echo "upgrade requires an existing current release symlink" >&2
  exit 6
}
previous_current="$(readlink -e -- "$remote_root/current")"
# Review the same environment snapshot that an unsuccessful deployment restores.
env_backup="$backup_root/env"
cp -p -- "$env_path" "$env_backup"
if [ -n "$reuse_package_venv_root" ]; then
  package_venv_root="$(check_reused_provider_root "$env_backup")"
  verify_cutover_locks
else
  mkdir -p -- "$runtime_root/package_venvs"
  if ! mkdir -- "$package_venv_root"; then
    if [[ -e "$package_venv_root" || -L "$package_venv_root" ]]; then
      echo "cannot reserve a new provider environment: $package_venv_root" >&2
      exit 6
    fi
    sudo -n mkdir -- "$package_venv_root"
    sudo -n chown "$(id -un):$(id -gn)" -- "$package_venv_root"
  fi
fi
# Refuse reuse before arming rollback or extracting over an editable install.
mkdir -p -- "$remote_root/releases" "$runtime_root"
mkdir -- "$release_root" || { echo "cannot reserve a new release: $release_root" >&2; exit 6; }
current_switched=0
api_switch_started=0
service_stopped=0
migration_stage=""
publisher_target_stage=""
reader_target_stage=""
peer_runtime_access_changed=0
peer_runtime_original_group=""
peer_runtime_original_mode=""
catalog_recovery_started=0
catalog_data_version=""
unit_path="/etc/systemd/system/$service_name.service"
unit_backup="$backup_root/unit"
shared_backup="$backup_root/shared"
[[ ! -L "$unit_path" && ! -L "$env_path" ]] || { echo "refusing symlink deployment target" >&2; exit 64; }
scripts_existed=0; publisher_existed=0; governance_existed=0
if sudo -n test -f "$unit_path"; then sudo -n cp "$unit_path" "$unit_backup"; fi
mkdir -p "$shared_backup"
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
require_service_stopped() {
  local state rc=0
  state="$(sudo -n systemctl is-active "$service_name.service" 2>/dev/null)" || rc=$?
  case "$state:$rc" in
    inactive:3|inactive:0|failed:3|failed:0) return 0 ;;
    *) echo "cannot confirm MarketHub stopped: $state (exit $rc)" >&2; return 1 ;;
  esac
}
restart_on_exit() {
  cleanup_upload_files || true
  restore_peer_runtime_access || true
  if [ -n "$migration_stage" ]; then sudo -n rm -rf "$migration_stage" || true; fi
  if [ -n "$publisher_target_stage" ]; then sudo -n rm -f "$publisher_target_stage" || true; fi
  if [ -n "$reader_target_stage" ]; then sudo -n rm -f "$reader_target_stage" || true; fi
  if [ "$catalog_recovery_started" = 1 ]; then
    verify_cutover_locks || { echo "unsafe catalog rollback; manual intervention required" >&2; return; }
    sudo -n systemctl stop "$service_name.service" >/dev/null 2>&1 || true
    echo "stock catalog recovery started; refusing incompatible legacy rollback and keeping MarketHub stopped" >&2
    return
  fi
  if [[ "$service_stopped" == 1 || "$api_switch_started" == 1 || "$current_switched" == 1 ]]; then
    verify_cutover_locks || { echo "unsafe rollback; preserving deployment" >&2; return; }
    if [ "$current_switched" = 1 ]; then
      # An unsuccessful health readback can leave the candidate serving requests.
      sudo -n systemctl stop "$service_name.service" || { echo "cannot stop candidate; preserving deployment" >&2; return; }
    fi
    require_service_stopped && verify_cutover_locks || { echo "unsafe rollback; preserving deployment" >&2; return; }
  fi
  if [ "$api_switch_started" = 1 ]; then
    python3 -I "$backup_root/api_venv.py" restore "$runtime_root" "$api_venv" || {
      echo "API environment rollback failed; refusing to restart MarketHub" >&2
      return
    }
  fi
  if [ "$current_switched" = 1 ] && [ -n "$previous_current" ]; then
    ln -sfn "$previous_current" "$remote_root/current.next"
    mv -Tf "$remote_root/current.next" "$remote_root/current"
  fi
  cp -pT --remove-destination -- "$env_backup" "$env_path"
  if sudo -n test -f "$unit_backup"; then sudo -n cp -pT --remove-destination -- "$unit_backup" "$unit_path"; fi
  verify_cutover_locks || { echo "unsafe rollback; preserving shared scripts and publisher" >&2; return; }
  rm -rf "$runtime_root/scripts" "$runtime_root/publisher"
  if [ "$scripts_existed" = 1 ]; then cp -a "$shared_backup/scripts" "$runtime_root/scripts"; fi
  if [ "$publisher_existed" = 1 ]; then cp -a "$shared_backup/publisher" "$runtime_root/publisher"; fi
  if [ "$governance_existed" = 1 ]; then sudo -n cp "$shared_backup/governance" /usr/local/sbin/markethub-storage-governance; else sudo -n rm -f /usr/local/sbin/markethub-storage-governance; fi
  if [[ "$service_stopped" == 1 || "$api_switch_started" == 1 || "$current_switched" == 1 ]]; then
    sudo -n systemctl daemon-reload || { echo "unit reload failed; refusing service restart" >&2; return; }
    require_service_stopped && verify_cutover_locks || { echo "unsafe rollback; refusing service restart" >&2; return; }
    sudo -n systemctl restart "$service_name.service" || { echo "previous service could not restart" >&2; return; }
    if ! health_readback "$(basename "$previous_current")" >/dev/null 2>&1; then
      echo "rollback failed: previous release health check also failed" >&2
    fi
  fi
}
trap restart_on_exit EXIT

test -f "$env_path"
if [ -n "$prepared_archive_sha256" ]; then
  python3 - "$archive_for_extraction" "$prepared_archive_sha256" <<'PY' | tar --no-same-owner -xzf - -C "$release_root"
from hashlib import sha256
from pathlib import Path
import sys

archive = Path(sys.argv[1]).read_bytes()
if sha256(archive).hexdigest() != sys.argv[2]:
    print("prepared archive changed before extraction", file=sys.stderr)
    raise SystemExit(65)
sys.stdout.buffer.write(archive)
PY
else
  tar --no-same-owner -xzf "$archive_for_extraction" -C "$release_root"
fi
printf '{"market_hub_commit":"%s","quote_mux_commit":"%s","quote_mux_packages_commit":"%s"}\n' "$market_hub_commit" "$quote_mux_commit" "$quote_mux_packages_commit" > "$release_root/release-inputs.json"
find "$release_root/MarketHub" -type f -name '*.sh' -exec chmod 0755 {} +
rm -rf "$release_root/QuoteMux_Packages/quotemux_packages.egg-info" "$release_root/QuoteMux_Packages/build"
service_group="$(id -gn "$service_user")"
install -m 0600 "$release_root/MarketHub/scripts/deploy/api_venv.py" "$backup_root/api_venv.py"
sudo -n chown -R "$service_user:$service_group" "$release_root"
# Keep the active interpreter untouched, including its editable QuoteMux path.
api_venv="$(python3 -I "$backup_root/api_venv.py" prepare "$runtime_root")"
readonly api_venv
bind_api_venv() {
  unset PYTHONHOME PYTHONUSERBASE PIP_TARGET PIP_PREFIX PIP_ROOT PIP_USER PIP_PYTHON
  export MARKETHUB_VENV_ROOT="$api_venv" MARKETHUB_PYTHON="$api_venv/bin/python"
  export VIRTUAL_ENV="$api_venv"
}
bind_api_venv
unset PYTHONPATH
export QUOTEMUX_PACKAGE_REPO_SPEC="$release_root/QuoteMux_Packages"
(
  # Peer migrations and the service must be able to read the installed modules.
  umask 022
  python3 -I -m venv "$api_venv"
  "$api_venv/bin/python" -I -m pip install --upgrade pip
  "$api_venv/bin/python" -I -m pip install -e "$release_root/QuoteMux"
  "$api_venv/bin/python" -I -m pip install -r "$release_root/MarketHub/requirements.txt"
  "$api_venv/bin/python" -I -m pip check
)
python3 "$release_root/MarketHub/migrations/storage_v2_20260823/sync_runtime_env.py" \
  --env-file "$env_path" \
  --app-root "$remote_root" \
  --runtime-root "$runtime_root" \
  --release-root "$release_root" \
  --package-venv-root "$package_venv_root"
# EnvironmentFile values take precedence over the unit's Environment entries
# on the target host. Keep all release-scoped paths in sync with this atomic
# candidate so the health version and imports cannot resolve to the previous
# current release.
"$api_venv/bin/python" - "$env_path" "$release_name" "$release_root" "$package_venv_root" <<'PY'
from pathlib import Path
import sys

env_path, release_name, release_root, package_venv_root = sys.argv[1:]
updates = {
    "MARKETHUB_RELEASE": release_name,
    "MARKETHUB_CODE_ROOT": release_root,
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
sudo -n chmod 0600 "$env_path"
sudo -n chown "$service_user:$service_group" "$env_path"
set -a
. "$env_path"
set +a
if [[ "$MARKETHUB_RUNTIME_ROOT" != "$runtime_root" ||
      "${MARKETHUB_GLOBAL_UPDATE_LOCK_PATH:-$runtime_root/locks/global-data-update.lock}" != "$global_lock_path" ||
      "${MARKETHUB_STOCK_BAR_MAINTENANCE_LOCK:-$runtime_root/audit/stock-bar-maintenance.lock}" != "$maintenance_lock_path" ]]; then
  echo "runtime root or lock settings changed during deployment" >&2
  exit 64
fi
verify_cutover_locks
application_db_owner="$MARKETHUB_DB_USER"
# 环境文件可能保留旧 current 的包源，安装当前 release 前必须以本次发布目录为准。
export QUOTEMUX_PACKAGE_REPO_SPEC="$release_root/QuoteMux_Packages"
export MARKETHUB_RUNTIME_ROOT="$runtime_root"
export MARKETHUB_ENV_PATH="$env_path"
bind_api_venv
export QUOTEMUX_PACKAGE_VENV_ROOT="$package_venv_root"
export QUOTEMUX_ALLOW_LOCAL_PACKAGE_REPO=true
if [ -n "$reuse_package_venv_root" ]; then
  # Reused provider environments already carry their runtime dependencies;
  # install the release source without forcing an online dependency refresh.
  export QUOTEMUX_RUNTIME_INSTALL_NO_DEPS=true
fi
export PYTHONPATH="$release_root/MarketHub/services/markethub_api:$release_root/QuoteMux/src:$release_root/MarketHub/services/markethub_api/src"
mkdir -p "$runtime_root/type=cache"
sudo -n chown -R "$(id -un):$(id -gn)" "$runtime_root/type=cache" || true
# Only the candidate is writable during staging. Never recurse over the shared
# parent, which can still contain environments used by the previous service.
if [ -n "$reuse_package_venv_root" ]; then
  sudo -n chown -R "$(id -un):$(id -gn)" -- "$package_venv_root" || true
fi
"$api_venv/bin/python" "$release_root/MarketHub/scripts/deploy/install_all_packages.py"
"$api_venv/bin/python" -I -m pip check
"$api_venv/bin/python" "$release_root/MarketHub/scripts/deploy/bootstrap_database.py"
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
      "$api_venv/bin/python" -c 'import json,sys; [print(value) for value in json.load(sys.stdin)]'
  )
  catalog_preflight_json="$(
    "$api_venv/bin/python" \
      "$release_root/MarketHub/migrations/stock_catalog_recovery_v1_20260910/release_migration.py" \
      preflight "${catalog_common_args[@]}" --health-url "$health_url"
  )"
  printf 'stock catalog recovery preflight: %s\n' "$catalog_preflight_json"
fi
run_privileged_migration() {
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
    # directory traversal so peer-mode migration can execute the candidate venv.
    peer_runtime_original_group="$(stat -c %G "$runtime_root")"
    peer_runtime_original_mode="$(stat -c %a "$runtime_root")"
    peer_runtime_access_changed=1
    sudo -n chgrp postgres "$runtime_root"
    sudo -n chmod g+x "$runtime_root"
    sudo -n -u postgres test -x "$api_venv/bin/python"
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
      "$api_venv/bin/python" "$migration_stage/code/release_migration.py"
    reader_role="$(sudo -n -u postgres sed -n 's/^QUOTEMUX_READ_DB_USER=//p' "$reader_stage" | tail -n 1)"
    test -n "$reader_role"
    set +e
    stock_name_history_verify_json="$(sudo -n -u postgres env \
      PYTHONPATH="$migration_stage/code" \
      "$api_venv/bin/python" "$migration_stage/code/stock_name_history_release_migration.py" verify \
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
        "$api_venv/bin/python" "$migration_stage/code/stock_name_history_release_migration.py" apply \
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
    bind_api_venv
    export PYTHONPATH="$release_root/MarketHub/services/markethub_api:$release_root/QuoteMux/src:$release_root/MarketHub/services/markethub_api/src"
    MARKETHUB_QUOTEMUX_FUTURES_PARTIAL_PUBLISHER_ENV="$publisher_stage" \
      MARKETHUB_QUOTEMUX_PUBLIC_READER_ENV="$reader_stage" \
      MARKETHUB_HEALTH_URL="$health_url" \
    MARKETHUB_QUOTEMUX_FUTURES_PARTIAL_SKIP_HEALTH_SNAPSHOT=1 \
      "$api_venv/bin/python" "$release_root/MarketHub/migrations/quotemux_futures_partial_v1_20260826/release_migration.py"
    reader_role="$(sed -n 's/^QUOTEMUX_READ_DB_USER=//p' "$reader_stage" | tail -n 1)"
    test -n "$reader_role"
    set +e
    stock_name_history_verify_json="$(PYTHONPATH="$release_root/MarketHub/services/markethub_api/src" \
      PGUSER="$MARKETHUB_DB_USER" PGPASSWORD="$MARKETHUB_DB_PASSWORD" \
      "$api_venv/bin/python" \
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
        "$api_venv/bin/python" \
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
  capture_reconcile_json="$("$api_venv/bin/python" -c 'import json; from quotemux.store import reconcile_stale_capture_runs; result = reconcile_stale_capture_runs(); print(json.dumps(result, ensure_ascii=False)); raise SystemExit(20 if result["active_capability_ids"] else 0)')"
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
    verify_cutover_locks
    if ! sudo -n systemctl stop "$service_name.service"; then
      echo "controlled service stop failed; keeping old release active" >&2
      exit 1
    fi
    service_stopped=1
    capture_post_stop_deadline=$((SECONDS + capture_drain_timeout_seconds))
    while true; do
      set +e
      capture_reconcile_json="$("$api_venv/bin/python" -c 'import json; from quotemux.store import reconcile_stale_capture_runs; result = reconcile_stale_capture_runs(); print(json.dumps(result, ensure_ascii=False)); raise SystemExit(20 if result["active_capability_ids"] else 0)')"
      capture_reconcile_status=$?
      set -e
      printf 'capture run reconciliation after stop: %s\n' "$capture_reconcile_json"
      if [ "$capture_reconcile_status" = 0 ]; then break 2; fi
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
  fi
  sleep "$capture_drain_retry_seconds"
done
# Confirm the old release is healthy before deliberately stopping it; post-start
# health is checked after the atomic current switch below.
if [ "$service_stopped" != 1 ]; then
  if [ -n "$previous_current" ]; then
    health_readback "$(basename "$previous_current")"
  else
    health_readback
  fi
  verify_cutover_locks
  if ! sudo -n systemctl stop "$service_name.service" >/dev/null 2>&1; then
    echo "controlled service stop failed before privileged migration; restoring old release" >&2
    exit 1
  fi
  service_stopped=1
fi
verify_cutover_locks
require_service_stopped
run_privileged_migration
# Complete all release-owned database migrations before the atomic current switch.
"$api_venv/bin/python" "$release_root/MarketHub/migrations/live_stock_bar_v1_20260902/release_migration.py" apply
"$api_venv/bin/python" "$release_root/MarketHub/migrations/live_stock_bar_v2_20260902/release_migration.py" apply
if [ -n "$stock_catalog_bundle" ]; then
  catalog_recovery_started=1
  catalog_apply_json="$(
    "$api_venv/bin/python" \
      "$release_root/MarketHub/migrations/stock_catalog_recovery_v1_20260910/release_migration.py" \
      apply "${catalog_common_args[@]}" --apply-token SPEC-3-CONTROLLER-APPLY
  )"
  printf 'stock catalog recovery apply: %s\n' "$catalog_apply_json"
  catalog_data_version="$(
    printf '%s' "$catalog_apply_json" |
      "$api_venv/bin/python" -c 'import json,sys; value=json.load(sys.stdin)["publication"]["data_version"]; assert value; print(value)'
  )"
fi
# 某些构建后端会在源码包目录重新生成 egg-info；发布产物不允许带入 root-owned 构建目录。
rm -rf "$release_root/QuoteMux_Packages/quotemux_packages.egg-info"
rm -rf "$release_root/QuoteMux_Packages/build"
rm -rf "$release_root/QuoteMux/src/quotemux.egg-info"
rm -rf "$release_root/QuoteMux/build"
sudo -n chown -R "$service_user:$service_group" "$release_root"
verify_cutover_locks
require_service_stopped
sudo -n -u "$service_user" test -x "$api_venv/bin/python"
api_switch_started=1
python3 -I "$backup_root/api_venv.py" activate "$runtime_root" "$api_venv"
python3 -I "$backup_root/api_venv.py" verify "$runtime_root" "$api_venv"
verify_cutover_locks
require_service_stopped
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
ExecStart=$runtime_root/.venv/bin/python $remote_root/current/MarketHub/services/markethub_api/app.py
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
sudo -n install -m 0644 /tmp/markethub-service "/etc/systemd/system/$service_name.service"
sudo -n systemctl daemon-reload
sudo -n systemctl enable "$service_name.service"
python3 -I "$backup_root/api_venv.py" verify "$runtime_root" "$api_venv"
verify_cutover_locks
require_service_stopped
sudo -n systemctl restart "$service_name.service"
for attempt in $(seq 1 20); do
  if health_readback "$release_name"; then
    api_base="${health_url%/api/health}"
    health_payload="$(curl -fsS "$health_url")"
    stock_data_version="$(printf '%s' "$health_payload" | "$api_venv/bin/python" -c 'import json, sys, urllib.parse; value = json.load(sys.stdin).get("data_version"); assert isinstance(value, str) and value; print(urllib.parse.quote(value, safe=""))')"
    if [ -n "$catalog_data_version" ] && [ "$stock_data_version" != "$catalog_data_version" ]; then
      echo "stock catalog recovery data_version mismatch: expected=$catalog_data_version actual=$stock_data_version" >&2
      exit 1
    fi
    if [ -n "$stock_catalog_bundle" ]; then
      catalog_verify_json="$(
        "$api_venv/bin/python" \
          "$release_root/MarketHub/migrations/stock_catalog_recovery_v1_20260910/release_migration.py" \
          verify "${catalog_common_args[@]}" --expected-data-version "$catalog_data_version"
      )"
      printf 'stock catalog recovery verify: %s\n' "$catalog_verify_json"
    fi
    curl -fsS "$api_base/api/stocks/name-history?limit=1&offset=0&data_version=$stock_data_version" |
      "$api_venv/bin/python" -c 'import json,sys; value=json.load(sys.stdin); assert value["data_version"] and value["total"] >= 1 and len(value["items"]) == 1'
    curl -fsS "$api_base/api/stocks/quotes?code=600000&freq=1d&count=1&data_version=$stock_data_version" >/dev/null
    strict_status="$(curl -sS -o /tmp/markethub-strict-futures.json -w '%{http_code}' "$api_base/api/futures/quotes/1m?codes=ag,al,AP,CF,cu,hc,i,j,m,MA,ni,p,ru,sc,T,TA,TF,v,y,lh,SA,ao,si&series_type=back_adjusted_continuous&start_time=2012-01-01%2009%3A01%3A00&end_time=2026-08-11%2015%3A00%3A00")"
    if [ "$strict_status" != 409 ]; then
      echo "strict futures readiness expected HTTP 409, got $strict_status" >&2
      exit 1
    fi
    mkdir -p "$runtime_root/scripts" "$runtime_root/publisher"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/global-data-update.sh" "$runtime_root/scripts/global-data-update.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/global-data-update-with-health.sh" "$runtime_root/scripts/global-data-update-with-health.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/resolve_closed_trading_day.py" "$runtime_root/scripts/resolve_closed_trading_day.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/data-health-check.sh" "$runtime_root/scripts/data-health-check.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/publication_health_gate.py" "$runtime_root/scripts/publication_health_gate.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/stock-intraday-capture-with-health.sh" "$runtime_root/scripts/stock-intraday-capture-with-health.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/stock-suspension-eligibility-reconcile.sh" "$runtime_root/scripts/stock-suspension-eligibility-reconcile.sh"
    install -m 0755 "$remote_root/current/MarketHub/scripts/maintenance/reconcile_stock_intraday_suspensions.py" "$runtime_root/scripts/reconcile-stock-intraday-suspensions.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/maintenance/run_stock_intraday_gap_backfill.py" "$runtime_root/scripts/run-stock-intraday-gap-backfill.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/maintenance/upsert_stock_30m_from_complete_1m.py" "$runtime_root/scripts/upsert-stock-30m-from-complete-1m.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/maintenance/capture_index_observation.py" "$runtime_root/scripts/capture-index-observation.py"
    install -m 0755 "$remote_root/current/MarketHub/scripts/dailyupdate/reconcile_task_center.py" "$runtime_root/scripts/reconcile_task_center.py"
    "$api_venv/bin/python" "$runtime_root/scripts/reconcile_task_center.py"
    "$api_venv/bin/python" "$runtime_root/scripts/reconcile_task_center.py" --task suspension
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
ExecStart=$runtime_root/.venv/bin/python $runtime_root/scripts/run-stock-intraday-gap-backfill.py --batch-size 50 --max-batches 500 --stop-at-utc 15:40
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
ExecStart=$runtime_root/.venv/bin/python $runtime_root/scripts/run-stock-intraday-gap-backfill.py --batch-size 50 --max-batches 500 --stop-at-utc 11:00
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
ExecStart=$runtime_root/.venv/bin/python $runtime_root/scripts/run-stock-intraday-gap-backfill.py --batch-size 50 --max-batches 500 --stop-at-utc 23:45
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
ExecStart=$runtime_root/.venv/bin/python $runtime_root/scripts/upsert-stock-30m-from-complete-1m.py --max-days 10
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
ExecStart=$runtime_root/.venv/bin/python $runtime_root/scripts/capture-index-observation.py --output-root $runtime_root/observability/indexes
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
ExecStart=$runtime_root/.venv/bin/python -m quotemux.live_bars_worker --recover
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
    cleanup_upload_files
    rm -f /tmp/markethub-service /tmp/markethub-live-bar-recovery.service /tmp/markethub-live-bar-recovery.timer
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
) 8>&- 9>&-
'@
$encodedRemoteScript = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($remoteScript.Replace("`r", "")))
$captureDrainServiceStopFlag = if ($AllowCaptureDrainServiceStop) { "1" } else { "0" }
try {
    $remoteArguments = @(
        $RemoteRoot, $releaseName, $remoteArchive, $RemoteRuntimeRoot, $RemoteEnvPath, $ServiceName,
        $ServiceUser, $HealthUrl, $marketHubCommit, $quoteMuxCommit, $quoteMuxPackagesCommit,
        $PrivilegedMigrationMode, $PrivilegedMigrationEnvPath, $CaptureDrainTimeoutSeconds,
        $CaptureDrainRetrySeconds, $captureDrainServiceStopFlag, $ReusePackageVenvRoot,
        $remoteStockCatalogBundle, $StockCatalogRunKey, $stockCatalogDirtyBase64, $PreparedReleaseArchiveSha256
    ) | ForEach-Object { ConvertTo-ShellArgument $_ }
    $remotePipeline = 'base64 --decode --ignore-garbage | bash -s -- ' + ($remoteArguments -join ' ')
    $remoteLauncher = "bash -o pipefail -c '" + $remotePipeline.Replace("'", "'\''") + "'"
    $encodedRemoteScript | ssh $HostName $remoteLauncher
    if ($LASTEXITCODE -ne 0) {
        throw "远端发布失败"
    }
}
catch {
    Clear-RemoteUpload @($remoteArchive, $remoteStockCatalogBundle)
    throw
}
# 服务重启后允许短暂启动窗口，健康检查固定在远端执行，避免本机解析或转发时序造成误报。
Invoke-NativeCommand -FilePath "ssh" -Arguments @($HostName, "curl -fsS --retry 20 --retry-delay 2 --retry-connrefused '$HealthUrl'")
Write-Output "部署完成: $RemoteRoot/releases/$releaseName"
