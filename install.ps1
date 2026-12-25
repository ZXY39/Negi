#requires -Version 5.1
<#
  G3KU one-line installer (Windows).

    iwr https://github.com/ZXY39/Negi/releases/latest/download/install.ps1 | iex

  Provisions uv (and therefore Python) on a machine that has neither, fetches the
  pinned checkout, syncs the locked environment and hands off to negi_bootstrap.py.
  Runtime code is not modified by this script.

  Negi-Setup.exe passes -Kit: the win-x64 offline kit it carries, holding the trimmed
  source tree, every wheel, a pinned CPython, uv and kit.json. That lane verifies the
  kit against this device and installs without touching an index or GitHub. Without
  -Kit the network lanes below are the install.
#>
param(
    [string]$Dir = (Join-Path $env:USERPROFILE 'Negi'),
    [string]$Ref = 'v1.12.10',
    [switch]$NoStart,
    [switch]$Upgrade,
    [switch]$NoPath,
    [switch]$NoShortcut,
    [switch]$NoUninstallEntry,
    [switch]$RefreshEntrySurface,
    [string]$Kit = '',
    [switch]$Mirror,
    [switch]$NoMirror,
    [string]$RollbackTransaction = ''
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# Windows PowerShell 5.1 started from a PowerShell 7 session inherits a PSModulePath
# whose first entries are Core-only module copies this engine cannot load, so
# auto-loaded cmdlets such as Get-FileHash disappear mid-install. Rebuild the value
# the operating system defines; a native 5.1 session already has exactly that value.
# ConstrainedLanguage refuses .NET method calls, so that lane keeps the inherited value.
if ($PSVersionTable.PSEdition -eq 'Desktop' -and $ExecutionContext.SessionState.LanguageMode -eq 'FullLanguage') {
    $machineModules = [Environment]::GetEnvironmentVariable('PSModulePath', 'Machine')
    $userModules = [Environment]::GetEnvironmentVariable('PSModulePath', 'User')
    $moduleParts = @()
    if ($machineModules) { $moduleParts += $machineModules }
    if ($userModules) { $moduleParts += $userModules }
    if ($moduleParts.Count -gt 0) { $env:PSModulePath = $moduleParts -join ';' }
}

if ($Mirror -and $NoMirror) {
    Write-Error '[install] -Mirror and -NoMirror cannot be combined'
}

$RepoOwner = 'ZXY39'
$RepoName = 'Negi'
$RepoGit = "https://github.com/$RepoOwner/$RepoName.git"
$RepoZip = "https://github.com/$RepoOwner/$RepoName/archive/${Ref}.zip"
$UvInstaller = 'https://astral.sh/uv/install.ps1'
# ConstrainedLanguage-safe uv bootstrap: the astral installer above is `irm | iex` of a
# script that calls non-core .NET methods, which that language mode refuses. The zip lane
# downloads the same official release artifact with cmdlets only. Pinned version; the
# astral CDN is tried first and GitHub second (same order the astral installer itself uses).
$UvVersion = '0.13.8'
$UvZipMirrors = @(
    "https://releases.astral.sh/github/uv/releases/download/$UvVersion",
    "https://github.com/astral-sh/uv/releases/download/$UvVersion"
)
# Mirrors are only used after the direct source fails, unless -Mirror asks for
# them up front. UV_DEFAULT_INDEX / UV_PYTHON_INSTALL_MIRROR keep working and
# suppress the automatic retry (they are an explicit choice already).
$PyPiMirror = 'https://pypi.tuna.tsinghua.edu.cn/simple'
$PythonMirror = 'https://mirror.sjtu.edu.cn/github-release/astral-sh/python-build-standalone/releases/download'
# ripgrep: the optional accelerator behind content_search's streaming lane for large
# targets. A missing binary is not an install failure - the tool falls back to the
# read-based implementation - so every download error here is a warning, never a throw.
$RgVersion = '16.0.0'
$RgBaseUrl = "https://github.com/BurntSushi/ripgrep/releases/download/$RgVersion"
$RgMirrorUrl = "https://mirror.sjtu.edu.cn/github-release/BurntSushi/ripgrep/releases/download/$RgVersion"
$RgAssets = @{
    'x86_64'  = @{
        Asset  = "ripgrep-$RgVersion-x86_64-pc-windows-msvc.zip"
        Sha256 = 'f418ae83e63046a94a7b5f3a44bf3a169f66e689164856ecee02547131c73931'
        Sub    = "ripgrep-$RgVersion-x86_64-pc-windows-msvc"
    }
    'aarch64' = @{
        Asset  = "ripgrep-$RgVersion-aarch64-pc-windows-msvc.zip"
        Sha256 = '3302ede09745d33ca2b287bf3c6434c54cb35c3b408a7d3a265939961add5a1a'
        Sub    = "ripgrep-$RgVersion-aarch64-pc-windows-msvc"
    }
}
# Kept across upgrades: the environment and everything the operator created.
$ProtectedEntries = @('.venv', '.runtime', '.g3ku', '.git')
# Per-user install surface outside the project root: the command stub, the icon
# the shortcuts point at, and the pointer that tells the stub where the code is.
$AppDisplayName = 'Negi'
$StateDir = Join-Path $env:LOCALAPPDATA $AppDisplayName
$UninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$AppDisplayName"

function Write-Step {
    param([string]$Message)
    Write-Host "[install] $Message"
}

function Invoke-Checked {
    param([string[]]$Command, [string]$Where)
    $exe = $Command[0]
    $rest = @($Command | Select-Object -Skip 1)
    # PowerShell 5.1 promotes native stderr to a terminating error under
    # $ErrorActionPreference='Stop', and uv writes ordinary progress there. The
    # exit code is the only failure signal, so relax the preference for the call
    # and push the child's output to the console instead of the success stream
    # (which is the caller's return value).
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $exe @rest 2>&1 | ForEach-Object { [string]$_ } | Out-Host
    }
    finally {
        $ErrorActionPreference = $saved
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Error "[install] failed: $exe $($rest -join ' ') (exit $LASTEXITCODE) in $Where"
    }
}

function Get-UvCommand {
    $found = Get-Command uv -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    foreach ($candidate in @((Join-Path $env:USERPROFILE '.local\bin\uv.exe'), (Join-Path $env:USERPROFILE '\.cargo\bin\uv.exe'))) {
        if (Test-Path $candidate) { return $candidate }
    }
    return $null
}

function Install-BundledUv {
    param([string]$Path)
    # The exe's {tmp} disappears after setup, and later upgrades (including the
    # web "restart and update" lane) need uv again. The official astral layout
    # is %USERPROFILE%\.local\bin, which Get-UvCommand already probes.
    if (-not $Path -or -not (Test-Path -LiteralPath $Path)) { return $null }
    $bin = Join-Path $env:USERPROFILE '.local\bin'
    $target = Join-Path $bin 'uv.exe'
    try {
        New-Item -ItemType Directory -Force -Path $bin | Out-Null
        Copy-Item -LiteralPath $Path -Destination $target -Force
    }
    catch {
        Write-Step "could not persist the bundled uv: $($_.Exception.Message)"
        return $null
    }
    return $target
}

function Get-DeviceKitPlatform {
    # Keeps the check honest: a kit is named for the machine it installs on, and a
    # win-x64 kit on an arm64 device (or a linux kit here) must be refused, not half-applied.
    if ($env:OS -ne 'Windows_NT') { return 'unknown' }
    $arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'x64' }
    return "win-$arch"
}

function Clear-LongPathTree {
    param([string]$Path)
    if (-not $Path -or -not (Test-Path -LiteralPath $Path)) { return }
    # A kit staging directory contains a copied CPython tree, and Remove-Item on
    # Windows PowerShell 5.1 cannot delete paths past MAX_PATH. Mirroring an empty
    # directory with robocopy is the purge that can.
    if ($env:OS -ne 'Windows_NT') {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
        return
    }
    $empty = Join-Path ([System.IO.Path]::GetTempPath()) ('negi-empty-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $empty | Out-Null
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & robocopy $empty $Path /MIR /NFL /NDL /NJH /NJS /NP | Out-Null
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $saved
        Remove-Item -LiteralPath $empty -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ($code -gt 7) { Write-Step "could not clear the kit staging directory (robocopy exit $code)" }
    Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
}

function Resolve-OfflineKit {
    param([string]$KitArg, [string]$RefValue, [switch]$RefExplicit, [string]$StageRoot)
    # A kit is a directory or a zip holding source/, wheels/, runtime/, uv and kit.json.
    # Nothing here reaches the network: the point of the kit is a device that cannot.
    if (-not (Test-Path -LiteralPath $KitArg)) {
        Write-Error "[install] -Kit not found: $KitArg"
    }
    $root = (Resolve-Path -LiteralPath $KitArg).Path
    if (-not (Test-Path -LiteralPath (Join-Path $root 'kit.json'))) {
        $tar = Join-Path $env:SystemRoot 'System32\tar.exe'
        if (-not (Test-Path -LiteralPath $tar)) { Write-Error '[install] bsdtar is required to open a kit archive' }
        $extracted = Join-Path $StageRoot 'kit'
        New-Item -ItemType Directory -Force -Path $extracted | Out-Null
        Invoke-Checked @($tar, '-xf', $root, '-C', $extracted) -Where $extracted
        $root = $extracted
    }
    $manifestPath = Join-Path $root 'kit.json'
    if (-not (Test-Path -LiteralPath $manifestPath)) { Write-Error "[install] no kit.json under $root" }
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json

    $device = Get-DeviceKitPlatform
    if ($manifest.platform -ne $device) {
        Write-Error "[install] this kit is for $($manifest.platform); this device is $device"
    }
    $initText = Get-Content -LiteralPath (Join-Path $root 'source\g3ku\__init__.py') -Raw
    if ($initText -notmatch '__version__\s*=\s*"([^"]+)"') {
        Write-Error '[install] the kit source declares no version'
    }
    $sourceVersion = $Matches[1]
    if ($sourceVersion -ne $manifest.version) {
        Write-Error "[install] kit.json says $($manifest.version) but its source declares $sourceVersion"
    }
    if ($RefExplicit -and $RefValue -and $RefValue -ne "v$sourceVersion") {
        Write-Error "[install] -Ref $RefValue conflicts with the kit's version v$sourceVersion"
    }
    $checked = 0
    $bytes = 0
    foreach ($wheel in @($manifest.wheels)) {
        $wheelPath = Join-Path (Join-Path $root 'wheels') $wheel.filename
        if (-not (Test-Path -LiteralPath $wheelPath)) {
            Write-Error "[install] kit is missing $($wheel.filename)"
        }
        $actual = (Get-FileHash -LiteralPath $wheelPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $wheel.sha256) {
            Write-Error "[install] kit wheel $($wheel.filename) does not match its recorded sha256"
        }
        $checked++
        $bytes += [int64]$wheel.size
    }
    $python = Join-Path $root $manifest.python_executable
    if (-not (Test-Path -LiteralPath $python)) { Write-Error "[install] kit interpreter is missing: $python" }
    $uvPath = Join-Path $root $manifest.uv_binary
    if (-not (Test-Path -LiteralPath $uvPath)) { Write-Error "[install] kit uv is missing: $uvPath" }
    # The requirement list is what the offline install actually reads. A kit built before
    # it existed carries no such field; under StrictMode reading a missing property is a
    # terminating error, so it is looked for by name first and refused with a sentence.
    $reqName = ''
    if ($manifest.PSObject.Properties.Name -contains 'requirements') { $reqName = [string]$manifest.requirements }
    if (-not $reqName) { Write-Error '[install] this kit has no requirements list; rebuild it from a newer tag' }
    $requirements = Join-Path $root $reqName
    if (-not (Test-Path -LiteralPath $requirements)) { Write-Error "[install] kit requirement list is missing: $requirements" }
    # ripgrep rides in the kit as an optional extra: older kits carry no field, and a kit
    # without it still installs (content_search just keeps the read-based search).
    $rgPath = $null
    if ($manifest.PSObject.Properties.Name -contains 'rg_binary') {
        $rgName = [string]$manifest.rg_binary
        if ($rgName) {
            $candidate = Join-Path $root $rgName
            if (Test-Path -LiteralPath $candidate) {
                if (($manifest.PSObject.Properties.Name -contains 'rg_sha256') -and $manifest.rg_sha256) {
                    $rgActual = (Get-FileHash -LiteralPath $candidate -Algorithm SHA256).Hash.ToLowerInvariant()
                    if ($rgActual -ne $manifest.rg_sha256) {
                        Write-Error '[install] kit ripgrep does not match its recorded sha256'
                    }
                }
                $rgPath = $candidate
            }
        }
    }
    Write-Step ("kit v$sourceVersion verified: $checked wheels ({0:N1} MB)" -f ($bytes / 1MB))
    return [pscustomobject]@{
        Root = $root
        Source = (Join-Path $root 'source')
        Wheels = (Join-Path $root 'wheels')
        Python = $python
        Uv = $uvPath
        Rg = $rgPath
        Requirements = $requirements
        Version = $sourceVersion
    }
}

function Install-Ripgrep {
    param($Kit)
    # content_search's streaming lane for large targets uses it; absence only costs
    # acceleration. Never throws: the whole function is a best-effort provisioning step.
    $bin = Get-UserBinDir
    New-Item -ItemType Directory -Force -Path $bin | Out-Null
    $target = Join-Path $bin 'rg.exe'
    if ($Kit -and $null -ne $Kit.Rg) {
        Copy-Item -LiteralPath $Kit.Rg -Destination $target -Force
        Write-Step "ripgrep copied from the kit to $target"
        return
    }
    $arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'aarch64' } else { 'x86_64' }
    $entry = $RgAssets[$arch]
    if (-not $entry) {
        Write-Warning "ripgrep: no build for $arch; content_search keeps the read-based search"
        return
    }
    if (Test-Path -LiteralPath $target) {
        $existing = & $target --version 2>$null | Select-Object -First 1
        if ($existing -match ('ripgrep ' + [regex]::Escape($RgVersion))) {
            Write-Step "ripgrep $RgVersion already installed"
            return
        }
    }
    $tmp = Join-Path $env:TEMP ('negi-rg-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    $zip = Join-Path $tmp $entry.Asset
    $ok = $false
    foreach ($base in @($RgBaseUrl, $RgMirrorUrl)) {
        try {
            Write-Step "downloading ripgrep $RgVersion from $base"
            Invoke-WebRequest -Uri "$base/$($entry.Asset)" -OutFile $zip -UseBasicParsing
            $ok = $true
            break
        }
        catch {
            Write-Step ("ripgrep download failed from " + $base + ": " + $_)
        }
    }
    if (-not $ok) {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
        Write-Warning 'ripgrep could not be downloaded; content_search keeps the read-based search'
        return
    }
    try {
        $actual = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $entry.Sha256) {
            Write-Warning 'ripgrep archive failed its sha256 check; keeping the current binary'
            return
        }
        Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force
        $src = Join-Path $tmp (Join-Path $entry.Sub 'rg.exe')
        if (-not (Test-Path -LiteralPath $src)) { throw "archive layout had no rg.exe under $($entry.Sub)" }
        Copy-Item -LiteralPath $src -Destination $target -Force
        Write-Step "ripgrep $RgVersion installed to $target"
    }
    catch {
        Write-Warning ("ripgrep install failed: " + $_ + '; content_search keeps the read-based search')
    }
    finally {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Test-ConstrainedLanguage {
    # Reading the session's language mode is a property read, allowed even when the mode
    # itself refuses non-core .NET method calls. Used to pick cmdlet-only lanes.
    return ($ExecutionContext.SessionState.LanguageMode -eq 'ConstrainedLanguage')
}

function Install-UvFromZip {
    # Cmdlet-only uv bootstrap for ConstrainedLanguage machines (and a fallback when the
    # astral installer fails). Downloads the official release zip and unpacks it with
    # Expand-Archive, persisting the binaries to the Get-UvCommand probe location so later
    # installs/upgrades hit uv locally and never bootstrap again. Avoids [System.IO.Path]
    # (a non-core type whose methods the mode refuses); $env:TEMP and [Guid] are safe.
    $arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'aarch64' } else { 'x86_64' }
    $asset = "uv-$arch-pc-windows-msvc.zip"
    $bin = Join-Path $env:USERPROFILE '.local\bin'
    New-Item -ItemType Directory -Force -Path $bin | Out-Null
    $tmp = Join-Path $env:TEMP ('negi-uv-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    $zip = Join-Path $tmp $asset
    $ok = $false
    foreach ($base in $UvZipMirrors) {
        try {
            Write-Step "downloading uv $UvVersion from $base"
            Invoke-WebRequest -Uri "$base/$asset" -OutFile $zip -UseBasicParsing
            $ok = $true
            break
        }
        catch {
            Write-Step ("uv download failed from " + $base + ": " + $_)
        }
    }
    if (-not $ok) {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
        Write-Error "[install] could not download uv $UvVersion ($asset) from any source; put uv.exe in $bin and rerun"
    }
    Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force
    foreach ($name in @('uv.exe', 'uvx.exe', 'uvw.exe')) {
        $src = Join-Path $tmp $name
        if (Test-Path -LiteralPath $src) {
            Copy-Item -LiteralPath $src -Destination (Join-Path $bin $name) -Force
        }
    }
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    Write-Step "uv $UvVersion installed to $bin"
}

function Ensure-Uv {
    $uv = Get-UvCommand
    if ($uv) {
        Write-Step "using uv: $uv"
        return $uv
    }
    if (Test-ConstrainedLanguage) {
        Write-Step 'uv not found; ConstrainedLanguage detected, installing uv from the official release zip'
        Install-UvFromZip
    }
    else {
        Write-Step 'uv not found, installing it from astral.sh'
        # Relax the preference so a failed astral run can fall back to the zip lane instead
        # of terminating; the exit code is the only failure signal (uv writes progress to stderr).
        $saved = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & powershell -NoProfile -ExecutionPolicy Bypass -Command "irm $UvInstaller | iex" 2>&1 | ForEach-Object { [string]$_ } | Out-Host
            $astralCode = $LASTEXITCODE
        }
        finally {
            $ErrorActionPreference = $saved
        }
        if ($astralCode -ne 0) {
            Write-Step "astral installer exited $astralCode; falling back to the official release zip"
            Install-UvFromZip
        }
    }
    $uv = Get-UvCommand
    if (-not $uv) {
        Write-Error '[install] uv installer finished but uv is still not reachable. Add %USERPROFILE%\.local\bin to PATH and rerun.'
    }
    return $uv
}

function Get-ProjectPin {
    param([string]$Root)
    $pinFile = Join-Path $Root '.python-version'
    if (-not (Test-Path $pinFile)) { return $null }
    $raw = Get-Content -LiteralPath $pinFile -Raw
    if ($raw) { return $raw.Trim() }
    return $null
}

function Get-DistributionExcludes {
    param([string]$Source, [switch]$FromGit)
    # The exclusion list travels inside the payload (packaging/distribution-excludes.txt),
    # so the installer never carries a second copy that could drift. -FromGit reads it out
    # of the fetched commit while the worktree is still empty.
    $names = @()
    if ($FromGit) {
        $saved = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $lines = @(& git -C $Source show 'HEAD:packaging/distribution-excludes.txt' 2>$null)
            $ok = ($LASTEXITCODE -eq 0)
        }
        finally { $ErrorActionPreference = $saved }
        if (-not $ok) { return @() }
    }
    else {
        $file = Join-Path $Source 'packaging\distribution-excludes.txt'
        if (-not (Test-Path -LiteralPath $file)) { return @() }
        $lines = @(Get-Content -LiteralPath $file)
    }
    foreach ($line in $lines) {
        $name = ('' + $line).Trim()
        if (-not $name -or $name.StartsWith('#')) { continue }
        if ($name -notmatch '^[A-Za-z0-9._-]+$' -or $name.Contains('..')) {
            Write-Error "[install] distribution exclusion '$name' is not a single top-level name"
        }
        $names += $name
    }
    return $names
}

function Get-CodeEntries {
    param([string]$Source)
    $excludes = @(Get-DistributionExcludes -Source $Source)
    return @(Get-ChildItem -LiteralPath $Source -Force | Where-Object {
        $ProtectedEntries -notcontains $_.Name -and
        $_.Name -ne '.git' -and
        $excludes -notcontains $_.Name
    })
}

function Write-TransactionRecord {
    param([object]$Record)
    $path = Join-Path $Record.Root '.g3ku\update-transaction.json'
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $path) | Out-Null
    $tmp = "$path.$([guid]::NewGuid().ToString('N')).tmp"
    $Record | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $tmp -Encoding UTF8
    Move-Item -LiteralPath $tmp -Destination $path -Force
}

$global:NegiTransactionLock = $null

function Open-TransactionLock {
    param([string]$Root)
    if ($null -ne $global:NegiTransactionLock) { return }
    $path = Join-Path $Root '.g3ku\update-transaction.lock'
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $path) | Out-Null
    try {
        $global:NegiTransactionLock = [System.IO.File]::Open($path, [System.IO.FileMode]::OpenOrCreate,
            [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    }
    catch [System.IO.IOException] {
        Write-Error '[install] another update or rollback holds the transaction lock'
    }
}

function Close-TransactionLock {
    if ($null -eq $global:NegiTransactionLock) { return }
    $global:NegiTransactionLock.Dispose()
    $global:NegiTransactionLock = $null
}

function Copy-LongPathTree {
    param([string]$Source, [string]$Destination)
    $item = Get-Item -LiteralPath $Source -Force
    if (-not $item.PSIsContainer) {
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Destination) | Out-Null
        Copy-Item -LiteralPath $Source -Destination $Destination -Force
        return
    }
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & robocopy $Source $Destination /E /COPY:DAT /DCOPY:DAT /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
        $code = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $saved }
    if ($code -gt 7) { Write-Error "[install] could not copy $Source to $Destination (robocopy exit $code)" }
}

function New-UpdateTransaction {
    param([string]$Root, [string]$Source, [string]$Ref)
    $Root = [System.IO.Path]::GetFullPath($Root).TrimEnd('\')
    $Source = (Resolve-Path -LiteralPath $Source).Path
    $id = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 8)
    $backup = Join-Path $Root ".g3ku\update-backups\$id"
    New-Item -ItemType Directory -Force -Path (Join-Path $backup 'code') | Out-Null
    $installerPath = [string]$PSCommandPath
    if (-not $installerPath) { $installerPath = [string]$MyInvocation.MyCommand.Path }
    if (-not $installerPath -or -not (Test-Path -LiteralPath $installerPath)) {
        Write-Error '[install] cannot snapshot the installer script; transactional upgrade refused'
    }
    $rollbackScript = Join-Path $backup 'rollback-install.ps1'
    Copy-Item -LiteralPath $installerPath -Destination $rollbackScript -Force
    $rollbackHelperSource = Join-Path $Source 'packaging\complete-update-rollback.ps1'
    $rollbackHelper = Join-Path $backup 'complete-update-rollback.ps1'
    if (Test-Path -LiteralPath $rollbackHelperSource) {
        Copy-Item -LiteralPath $rollbackHelperSource -Destination $rollbackHelper -Force
    }
    $record = [ordered]@{
        id = $id
        ref = $Ref
        root = $Root
        source = $Source
        backup_dir = $backup
        rollback_script = $rollbackScript
        rollback_helper = $rollbackHelper
        rollback_helper_started = $false
        code_entries = @()
        environment_entries = @()
        snapshot_complete = $false
        created_at = (Get-Date).ToUniversalTime().ToString('o')
        status = 'snapshotting'
    }
    $manifest = Join-Path $backup 'manifest.json'
    $record | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $manifest -Encoding UTF8
    Write-TransactionRecord -Record $record
    $records = @()
    foreach ($entry in @(Get-CodeEntries -Source $Source)) {
        $target = Join-Path $Root $entry.Name
        $existed = Test-Path -LiteralPath $target
        if ($existed) {
            $saved = Join-Path $backup "code\$($entry.Name)"
            Copy-LongPathTree -Source $target -Destination $saved
        }
        $records += [ordered]@{ name = $entry.Name; existed = $existed }
    }
    $environmentRecords = @()
    foreach ($name in @('.venv', '.runtime')) {
        $environmentRecords += [ordered]@{
            name = $name
            existed = (Test-Path -LiteralPath (Join-Path $Root $name))
        }
    }
    $record.code_entries = @($records)
    $record.environment_entries = @($environmentRecords)
    $record | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $manifest -Encoding UTF8
    return $record
}

function Protect-UpdateEnvironment {
    param([object]$Transaction)
    foreach ($entry in @($Transaction.environment_entries)) {
        if (-not [bool]$entry.existed) { continue }
        $source = Join-Path $Transaction.Root $entry.name
        Copy-LongPathTree -Source $source -Destination (Join-Path $Transaction.backup_dir $entry.name)
    }
}

function Assert-UpdateSnapshot {
    param([object]$Transaction)
    foreach ($entry in @($Transaction.code_entries)) {
        if ([bool]$entry.existed -and -not (Test-Path -LiteralPath (Join-Path $Transaction.backup_dir "code\$($entry.name)"))) {
            Write-Error "[install] incomplete code snapshot for $($entry.name); original tree is untouched"
        }
    }
    foreach ($entry in @($Transaction.environment_entries)) {
        if ([bool]$entry.existed -and -not (Test-Path -LiteralPath (Join-Path $Transaction.backup_dir $entry.name))) {
            Write-Error "[install] incomplete environment snapshot for $($entry.name); original environment is untouched"
        }
    }
}

function Remove-TransactionPath {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSIsContainer) {
        Clear-LongPathTree -Path $Path
        if (Test-Path -LiteralPath $Path) { Write-Error "[install] could not remove $Path; rollback refused" }
    }
    else {
        Remove-Item -LiteralPath $Path -Force -ErrorAction Stop
    }
}

function Restore-UpdateTransaction {
    param([string]$Root, [string]$TransactionId = 'latest')
    $Root = [System.IO.Path]::GetFullPath($Root).TrimEnd('\')
    $latest = ($TransactionId -eq 'latest')
    $backupRoot = Join-Path $Root '.g3ku\update-backups'
    $backup = $null
    if ($TransactionId -eq 'latest') {
        $activePath = Join-Path $Root '.g3ku\update-transaction.json'
        if (-not (Test-Path -LiteralPath $activePath)) { Write-Error '[install] no active update transaction to roll back' }
        $active = Get-Content -LiteralPath $activePath -Raw | ConvertFrom-Json
        $TransactionId = [string]$active.id
        $backup = Get-Item -LiteralPath (Join-Path $backupRoot $TransactionId) -ErrorAction SilentlyContinue
    } else {
        $backup = Get-Item -LiteralPath (Join-Path $backupRoot $TransactionId) -ErrorAction SilentlyContinue
    }
    if (-not $backup) { Write-Error "[install] no update transaction to roll back: $TransactionId" }
    Open-TransactionLock -Root $Root
    $manifest = Join-Path $backup.FullName 'manifest.json'
    $record = Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json
    if ($latest -and @('verified', 'rolled_back', 'aborted') -contains [string]$record.status) {
        Close-TransactionLock
        return
    }
    if ([string]$record.status -eq 'snapshotting' -and -not [bool]$record.snapshot_complete) {
        $record.status = 'aborted'
        $record | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $manifest -Encoding UTF8
        Write-TransactionRecord -Record $record
        Close-TransactionLock
        return
    }
    if (-not [bool]$record.snapshot_complete) { Write-Error '[install] transaction snapshot is incomplete; refusing rollback' }
    $recordRoot = [System.IO.Path]::GetFullPath([string]$record.root).TrimEnd('\')
    if ($recordRoot -ine $Root) { Write-Error '[install] transaction root mismatch; refusing rollback' }
    $transaction = [pscustomobject]@{
        Root = $Root
        backup_dir = $backup.FullName
        code_entries = $record.code_entries
        environment_entries = $record.environment_entries
    }
    Assert-UpdateSnapshot -Transaction $transaction
    Stop-ExistingRuntime -Root $Root -BootstrapRoot (Join-Path $backup.FullName 'code')
    foreach ($entry in @($record.code_entries)) {
        $target = Join-Path $Root $entry.name
        Remove-TransactionPath -Path $target
        if ([bool]$entry.existed) {
            $saved = Join-Path $backup.FullName "code\$($entry.name)"
            Copy-LongPathTree -Source $saved -Destination $target
            if (-not (Test-Path -LiteralPath $target)) { Write-Error "[install] restored code is missing: $target" }
        }
    }
    foreach ($entry in @($record.environment_entries)) {
        $target = Join-Path $Root $entry.name
        Remove-TransactionPath -Path $target
        if ([bool]$entry.existed) {
            $saved = Join-Path $backup.FullName $entry.name
            Copy-LongPathTree -Source $saved -Destination $target
            if (-not (Test-Path -LiteralPath $target)) { Write-Error "[install] restored environment is missing: $target" }
        }
    }
    $record.status = 'rolled_back'
    $record | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $manifest -Encoding UTF8
    Write-TransactionRecord -Record $record
    Close-TransactionLock
}

function Complete-UpdateTransaction {
    param([object]$Transaction)
    $Transaction.status = 'verified'
    $Transaction | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $Transaction.backup_dir 'manifest.json') -Encoding UTF8
    Write-TransactionRecord -Record $Transaction
    Prune-UpdateBackups -Root $Transaction.Root
    Close-TransactionLock
}

function Prune-UpdateBackups {
    param([string]$Root)
    $backupRoot = Join-Path $Root '.g3ku\update-backups'
    if (-not (Test-Path -LiteralPath $backupRoot)) { return }
    $old = @(Get-ChildItem -LiteralPath $backupRoot -Directory | Sort-Object Name -Descending | Select-Object -Skip 2)
    foreach ($item in $old) { Clear-LongPathTree -Path $item.FullName }
}

function Resolve-BootstrapPython {
    param([string]$Root)
    # The reaper imports negi_bootstrap, so it needs the environment's packages: the
    # kit runtime under .runtime is a bare interpreter and cannot import the project.
    # It stays as the fallback for a device whose .venv interpreter itself is dead.
    $candidates = @(
        (Join-Path $Root '.venv\Scripts\python.exe'),
        (Join-Path $Root '.venv\bin\python'),
        (Join-Path $Root '.runtime\negi-python\python.exe')
    )
    $onPath = Get-Command python -ErrorAction SilentlyContinue
    if ($onPath) { $candidates += $onPath.Source }
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        foreach ($candidate in $candidates) {
            if (-not (Test-Path -LiteralPath $candidate)) { continue }
            & $candidate -c 'import encodings' 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) { return $candidate }
        }
    }
    finally { $ErrorActionPreference = $saved }
    return $null
}

function Stop-ExistingRuntime {
    param([string]$Root, [string]$BootstrapRoot = $Root)
    if (-not (Test-Path -LiteralPath (Join-Path $BootstrapRoot 'negi_bootstrap.py'))) {
        Write-Step 'rollback snapshot has no bootstrap script; no runtime reaper is available'
        return
    }
    $python = Resolve-BootstrapPython -Root $Root
    if (-not $python) { Write-Step 'no external Python available; no running Negi process can be reaped'; return }
    $oldPath = $env:PYTHONPATH
    $env:PYTHONPATH = $BootstrapRoot
    Push-Location -LiteralPath $BootstrapRoot
    try {
        $script = @'
import json
import sys
from pathlib import Path
import negi_bootstrap as bootstrap
bootstrap.PROJECT_ROOT = Path(sys.argv[1])
port = bootstrap._web_bind_port()
report = bootstrap.reap_existing_runtime_processes(port)
print('NEGI_REAP=' + json.dumps(report))
raise SystemExit(1 if report.get('remaining') else 0)
'@
        & $python -c $script $Root
        if ($LASTEXITCODE -ne 0) { Write-Error '[install] existing Negi runtime refused to stop; upgrade aborted before file changes' }
    }
    finally {
        Pop-Location
        $env:PYTHONPATH = $oldPath
    }
}

function Test-ProjectEnvironment {
    param([string]$Root, [string]$Uv)
    $python = Get-VenvPython -Root $Root
    $oldPath = $env:PYTHONPATH
    $env:PYTHONPATH = $Root
    try {
        & $python -m g3ku.deployment.environment_smoke --root $Root --uv $Uv
        if ($LASTEXITCODE -ne 0) { Write-Error '[install] environment smoke failed; refusing to commit the update' }
    }
    finally { $env:PYTHONPATH = $oldPath }
}

function Copy-CheckoutInto {
    param([string]$Source, [string]$Root, [switch]$KeepProtected)
    # Top-level merge: environment and operator data are never touched on an
    # upgrade. Files the new release deleted stay behind until a reinstall.
    $excludes = Get-DistributionExcludes -Source $Source
    if ($KeepProtected) {
        # Only an upgrade has a "previous version" to compare against: the copy lane has no
        # index, so the installed-tree fingerprint is what separates a file this device edited
        # from a file the release itself changed. With no fingerprint yet (the first upgrade
        # after a fresh install) nothing is claimed -- no false positives.
        Invoke-LocalEdits -From $Source -Root $Root -Arguments @('preserve-copy', '--root', $Root, '--new', $Source, '--ref', $Ref, '--data-root', (Join-Path $Root '.g3ku'))
    }
    Get-ChildItem -LiteralPath $Source -Force | ForEach-Object {
        if ($KeepProtected -and $ProtectedEntries -contains $_.Name) { return }
        if ($_.Name -eq '.git' -and (Test-Path (Join-Path $Root '.git'))) { return }
        if ($excludes -contains $_.Name) { return }
        Copy-Item -LiteralPath $_.FullName -Destination $Root -Recurse -Force
    }
}

function Get-CheckoutVersion {
    param([string]$Checkout)
    $initFile = Join-Path $Checkout 'g3ku\__init__.py'
    if (-not (Test-Path -LiteralPath $initFile)) { return '' }
    $text = Get-Content -LiteralPath $initFile -Raw
    if ($text -match '__version__\s*=\s*"([^"]+)"') { return $Matches[1] }
    return ''
}

function Get-CheckoutStage {
    param([string]$StageRoot, [switch]$Archive, [object]$Kit = $null)
    if ($Kit) {
        # The kit already holds the tree; no clone and no archive download, because the
        # device it is meant for cannot reach GitHub either.
        Write-Step "using the offline kit's source tree (v$($Kit.Version))"
        return $Kit.Source
    }
    if (-not $Archive -and (Get-Command git -ErrorAction SilentlyContinue)) {
        $target = Join-Path $StageRoot 'checkout'
        Write-Step "git clone --depth 1 --branch $Ref (staged)"
        Invoke-Checked @('git', 'clone', '--depth', '1', '--branch', $Ref, '--no-checkout', $RepoGit, $target) -Where $target
        # Sparse rules, never a delete: skipping the files after checkout would leave
        # every one of them reported as removed, and -Upgrade's first guard is "no
        # tracked changes", so a delete would lock the device out of upgrading forever.
        # The rules live in .git and travel with it, so later checkouts stay trimmed too.
        $excludes = Get-DistributionExcludes -Source $target -FromGit
        if (@($excludes).Count -gt 0) {
            $patterns = @('/*')
            foreach ($name in $excludes) { $patterns += "!/$name/" }
            Write-Step "sparse checkout: excluding $($excludes -join ', ')"
            Invoke-Checked (@('git', '-C', $target, 'sparse-checkout', 'set', '--no-cone') + $patterns) -Where $target
        }
        Invoke-Checked @('git', '-C', $target, 'checkout') -Where $target
        return $target
    }
    Write-Step "downloading $RepoZip"
    $zip = Join-Path $StageRoot 'source.zip'
    Invoke-WebRequest -Uri $RepoZip -OutFile $zip -UseBasicParsing
    $expanded = Join-Path $StageRoot 'expanded'
    Expand-Archive -LiteralPath $zip -DestinationPath $expanded -Force
    $inner = Get-ChildItem -LiteralPath $expanded -Directory | Select-Object -First 1
    if (-not $inner) {
        Write-Error "[install] archive for $Ref contained no top-level directory"
    }
    return $inner.FullName
}

function Install-CodeInto {
    param([string]$Root, [switch]$KeepProtected, [switch]$Archive, [object]$Kit = $null, [string]$Checkout = '')
    if (-not $Checkout) {
        $stageRoot = Join-Path ([System.IO.Path]::GetTempPath()) ('negi-stage-' + [Guid]::NewGuid().ToString('N'))
        try {
            New-Item -ItemType Directory -Force -Path $stageRoot | Out-Null
            $Checkout = Get-CheckoutStage -StageRoot $stageRoot -Archive:$Archive -Kit $Kit
            Copy-CheckoutInto -Source $Checkout -Root $Root -KeepProtected:$KeepProtected
        }
        finally {
            Remove-Item -LiteralPath $stageRoot -Recurse -Force -ErrorAction SilentlyContinue
        }
        return
    }
    Copy-CheckoutInto -Source $Checkout -Root $Root -KeepProtected:$KeepProtected
}

function Resolve-UpgradePython {
    param([string]$Root)
    foreach ($candidate in @((Join-Path $Root '.venv\bin\python'), (Join-Path $Root '.venv\Scripts\python.exe'))) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    return $null
}

function Invoke-LocalEdits {
    param([string]$From, [string]$Root, [string[]]$Arguments)
    # Local edits that the swap cannot keep are described by one module on both lanes
    # (`g3ku/update_local_edits.py` owns the manifest shape, the batch directory and the
    # retention bound). This helper only calls it at the right moment, and a protection
    # step must never hold up the upgrade: with no interpreter yet (a fresh install has no
    # venv) or no module yet (a device upgrading from before this release) it stays silent.
    $python = Resolve-UpgradePython -Root $Root
    if (-not $python) { return }
    $savedPreference = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    # The protection step reads the operator's own tree; it must not leave __pycache__ behind.
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $line = ''
    try {
        Push-Location $From
        try {
            $line = & $python '-m' 'g3ku.update_local_edits' @Arguments 2>$null | Select-Object -Last 1
        }
        finally {
            Pop-Location
        }
    }
    finally {
        $ErrorActionPreference = $savedPreference
    }
    $line = [string]$line
    if ($line -notlike 'NEGI_LOCAL_EDITS*') { return }
    if ($line -like '*error:*') {
        Write-Step "local-edit protection failed: $($line -replace '^NEGI_LOCAL_EDITS\s*', '')"
        return
    }
    if ($line -eq 'NEGI_LOCAL_EDITS none') { return }
    Write-Step "local edits batch: $($line -replace '^NEGI_LOCAL_EDITS\s*', '')"
}

function Test-TrackedChanges {
    param([string]$Root)
    # Only content differences of tracked files count: untracked entries (market
    # skills, bridge artifacts, local scripts) are never empty on a real device, so
    # counting them would flag every upgrade. The check uses diff, not status --
    # on autocrlf devices git checks out CRLF while the runtime writes LF back, and
    # status reports that byte-identical line-ending difference as modified (measured:
    # same blob hash); diff normalizes and calls it clean. --cached covers staged-only
    # edits. PS 5.1 under 'Stop' promotes a native command's stderr to a terminating
    # error, and git warns on exactly this kind of tree; relax it like Invoke-Checked
    # does and trust only the exit code.
    $savedPreference = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & git -C $Root diff --quiet --ignore-cr-at-eol 2>$null
        $worktreeDirty = ($LASTEXITCODE -ne 0)
        & git -C $Root diff --cached --quiet --ignore-cr-at-eol 2>$null
        $stagedDirty = ($LASTEXITCODE -ne 0)
    }
    finally {
        $ErrorActionPreference = $savedPreference
    }
    return ($worktreeDirty -or $stagedDirty)
}

function Save-TrackedChanges {
    param([string]$Root, [string]$Label)
    # Local edits are neither overwritten nor turned into a permanent upgrade
    # blocker: the whole tracked working tree goes into a stash before the code is
    # swapped and is put back afterwards. `git stash` writes commit objects and
    # therefore needs an identity, which a freshly installed device does not have --
    # an upgrade must not stall on git config, so one is supplied inline.
    $savedPreference = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $code = 1
    try {
        & git -C $Root -c user.name=negi-upgrade -c user.email=negi-upgrade@localhost stash push --quiet --message $Label 2>&1 | ForEach-Object { [string]$_ } | Out-Host
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $savedPreference
    }
    if ($code -ne 0) {
        Write-Error "[install] could not stash the local edits in $Root; commit or discard them before upgrading"
    }
}

function Restore-TrackedChanges {
    param([string]$Root, [string]$Label)
    # A conflict means the new release touched the same lines. The old repair dropped the
    # whole merge with `reset --hard`, which also wiped the edits that did *not* conflict,
    # and the operator only ever saw "update succeeded". Now only the genuinely unmerged
    # paths go back to the release content -- a tree handed to a live process must carry no
    # conflict markers -- the rest stays applied, and the batch is written out as an object
    # the settings row and Negi can both read.
    $savedPreference = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $code = 1
    try {
        & git -C $Root stash pop --quiet 'stash@{0}' 2>&1 | ForEach-Object { [string]$_ } | Out-Host
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $savedPreference
    }
    if ($code -eq 0) {
        Write-Step 'local edits restored'
        return
    }
    Write-Step "local edits conflict with $Ref; kept in git stash as $Label (resolve with: git -C $Root stash pop)"
    Invoke-LocalEdits -From $Root -Root $Root -Arguments @('preserve-git', '--root', $Root, '--ref', $Ref, '--label', $Label, '--data-root', (Join-Path $Root '.g3ku'))
}

function Update-GitCheckout {
    param([string]$Root)
    $label = 'negi-upgrade-' + (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')
    $stashed = $false
    if (Test-TrackedChanges -Root $Root) {
        Write-Step "local edits to tracked files found; stashing them as $label (restored after the upgrade)"
        Save-TrackedChanges -Root $Root -Label $label
        $stashed = $true
    }
    try {
        # Fetch depth follows this tree's own shape. A one-line-installed device is
        # already shallow, so `--depth 1` skips history it never had; a full-history
        # checkout (a developer's own machine) collapses to one commit under `--depth 1`,
        # which takes `git log`, `git blame` and any history-based reading down with it
        # (measured: 3 -> 1 commits, plus a new `.git/shallow`). Keep the fast path only
        # where it costs nothing.
        if (Test-Path -LiteralPath (Join-Path $Root '.git\shallow')) {
            Write-Step "git fetch --depth 1 origin $Ref"
            Invoke-Checked @('git', '-C', $Root, 'fetch', '--depth', '1', 'origin', $Ref) -Where $Root
        } else {
            Write-Step "git fetch origin $Ref (this checkout keeps its history: not a shallow clone)"
            Invoke-Checked @('git', '-C', $Root, 'fetch', 'origin', $Ref) -Where $Root
        }
        Invoke-Checked @('git', '-C', $Root, 'checkout', '--detach', 'FETCH_HEAD') -Where $Root
        Write-Step "code updated to $Ref"
    }
    catch {
        # A failed fetch leaves the tree on the old commit, so put the edits back
        # before rethrowing: a failed upgrade must not hide them in the stash.
        if ($stashed) { Restore-TrackedChanges -Root $Root -Label $label }
        throw
    }
    if ($stashed) { Restore-TrackedChanges -Root $Root -Label $label }
}

function Update-Code {
    param([string]$Root, [object]$Kit = $null, [string]$Checkout = '')
    if ($Kit) {
        if (Test-Path (Join-Path $Root 'pyproject.toml')) {
            if (-not $Upgrade) {
                Write-Step "checkout already present at $Root, code untouched (pass -Upgrade to update it)"
                return
            }
            if (Test-Path (Join-Path $Root '.git')) {
                # Copying a kit over a git checkout leaves that .git describing a
                # different tree, and -Upgrade's first guard is "no tracked changes" -
                # the device would be unable to upgrade by either lane afterwards.
                Write-Step "[install] $Root is a git checkout; a kit upgrade would leave it inconsistent with its own .git. Remove $Root\.git first if the kit should own this tree."
                exit 1
            }
            Write-Step "upgrading code from the kit v$($Kit.Version) (keeping .venv and .g3ku)"
            Install-CodeInto -Root $Root -KeepProtected -Kit $Kit -Checkout $Checkout
            return
        }
        New-Item -ItemType Directory -Force -Path $Root | Out-Null
        Install-CodeInto -Root $Root -Kit $Kit -Checkout $Checkout
        return
    }
    if (Test-Path (Join-Path $Root 'pyproject.toml')) {
        if (-not $Upgrade) {
            Write-Step "checkout already present at $Root, code untouched (pass -Upgrade to update it)"
            return
        }
        if ((Test-Path (Join-Path $Root '.git')) -and (Get-Command git -ErrorAction SilentlyContinue)) {
            Update-GitCheckout -Root $Root
            return
        }
        if (Test-Path (Join-Path $Root '.git')) {
            Write-Error "[install] $Root is a git checkout but git is unavailable; install git so the upgrade stays consistent"
        }
        Write-Step "upgrading code from the $Ref source archive (keeping .venv and .g3ku)"
        Install-CodeInto -Root $Root -KeepProtected -Archive -Checkout $Checkout
        return
    }
    New-Item -ItemType Directory -Force -Path $Root | Out-Null
    if (Test-Path (Join-Path $Root '.g3ku\config.json')) {
        # A device whose uninstall kept its data: the code is gone but the
        # passphrase, sessions and tasks are still here, so adopt them instead of
        # initializing a second project.
        Write-Step "adopting the data root already present at $Root (config, sessions and keys kept)"
    }
    Install-CodeInto -Root $Root -Checkout $Checkout
}

function Invoke-UvCapture {
    param([string[]]$Command)
    # uv writes progress to stderr; capture both streams without letting PS 5.1
    # promote stderr into a terminating error, and keep the exit code for retries.
    $exe = $Command[0]
    $rest = @($Command | Select-Object -Skip 1)
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = @(& $exe @rest 2>&1 | ForEach-Object { [string]$_ })
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $saved
    }
    foreach ($line in $lines) { Write-Host $line }
    return @{ Code = $code }
}

function Test-ProjectPythonHealthy {
    param([string]$Root, [string]$Pin)
    # A missing or broken .venv is a normal "no" (fresh install, or the base
    # interpreter moved away): Get-VenvPython Write-Errors on absence and a
    # damaged redirector can refuse to spawn, so neither may escape as a
    # terminating error under $ErrorActionPreference = 'Stop'.
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $venvPython = Get-VenvPython -Root $Root 2>$null
        if (-not $venvPython -or -not (Test-Path -LiteralPath $venvPython)) { return $false }
        & $venvPython -c "import sys; raise SystemExit(0 if '.'.join(map(str, sys.version_info[:2])) == '$Pin' else 1)" 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $saved
    }
}

function Install-ProjectPython {
    param([string]$uv, [string]$Pin)
    Write-Step "uv python install $Pin"
    $first = Invoke-UvCapture @($uv, 'python', 'install', $Pin)
    if ($first['Code'] -eq 0) { return }
    if ($NoMirror -or $env:UV_PYTHON_INSTALL_MIRROR) {
        Write-Error "[install] uv python install failed (exit $($first['Code'])); set UV_PYTHON_INSTALL_MIRROR to a reachable mirror and rerun"
    }
    Write-Step "python download failed; retrying via $PythonMirror"
    $env:UV_PYTHON_INSTALL_MIRROR = $PythonMirror
    $second = Invoke-UvCapture @($uv, 'python', 'install', $Pin)
    if ($second['Code'] -ne 0) {
        Write-Error "[install] uv python install failed direct and via $PythonMirror; set UV_PYTHON_INSTALL_MIRROR yourself"
    }
}

function Sync-ProjectEnvironment {
    param([string]$uv)
    Write-Step 'uv sync --frozen'
    $first = Invoke-UvCapture @($uv, 'sync', '--frozen')
    if ($first['Code'] -eq 0) { return }
    if ($NoMirror -or $env:UV_DEFAULT_INDEX) {
        Write-Error "[install] uv sync failed (exit $($first['Code'])); set UV_DEFAULT_INDEX to a reachable index and rerun"
    }
    Write-Step "dependency download failed; retrying via $PyPiMirror"
    $env:UV_DEFAULT_INDEX = $PyPiMirror
    $second = Invoke-UvCapture @($uv, 'sync', '--frozen')
    if ($second['Code'] -ne 0) {
        Write-Error "[install] uv sync failed with PyPI and $PyPiMirror; set UV_DEFAULT_INDEX yourself"
    }
}

function Install-OfflineEnvironment {
    param([object]$Kit, [string]$Root)
    # The venv records its base interpreter, so the kit's runtime has to be somewhere
    # permanent before the venv is built - not inside the staging directory that is
    # deleted when the install finishes.
    $runtimeHome = Join-Path $Root '.runtime'
    $runtimeTarget = Join-Path $runtimeHome 'negi-python'
    $sourceRuntime = Split-Path -Parent $Kit.Python
    if ((Split-Path -Leaf $sourceRuntime) -eq 'bin') { $sourceRuntime = Split-Path -Parent $sourceRuntime }
    if (Test-Path -LiteralPath $runtimeTarget) { Clear-LongPathTree -Path $runtimeTarget }
    New-Item -ItemType Directory -Force -Path $runtimeHome | Out-Null
    Copy-Item -LiteralPath $sourceRuntime -Destination $runtimeTarget -Recurse -Force
    $python = if ($env:OS -eq 'Windows_NT') { Join-Path $runtimeTarget 'python.exe' } else { Join-Path $runtimeTarget 'bin/python3' }
    if (-not (Test-Path -LiteralPath $python)) {
        Write-Error "[install] the copied kit runtime has no interpreter at $python"
    }
    $uv = Get-UvCommand
    if (-not $uv) { $uv = Install-BundledUv -Path $Kit.Uv }
    if (-not $uv) {
        Write-Error '[install] neither the kit nor the device provides uv, so the environment cannot be built offline'
    }
    # Only a venv this lane could have built is reused: its base interpreter has to be the
    # runtime copied above, and its interpreter has to still be there. uv traverses
    # whatever `pyvenv.cfg` records as `home`, and an online bootstrap points it at the
    # minor-version alias uv keeps under %APPDATA%\uv\python - a junction created by a
    # non-elevated process. A child process that inherited Setup's RedirectionGuard cannot
    # traverse such a junction at all ("os error 448: the path contains an untrusted mount
    # point"), so the upgrade would fail on a venv that is perfectly healthy in a terminal.
    # Rebuilding from the kit's plain directory costs seconds, is covered by the transaction
    # snapshot, and also clears the shell left behind when a venv is layered on the device's
    # own Python instead of this runtime.
    $venvDir = Join-Path $Root '.venv'
    $existingHome = ''
    $venvCfg = Join-Path $venvDir 'pyvenv.cfg'
    if (Test-Path -LiteralPath $venvCfg) {
        $cfgText = Get-Content -LiteralPath $venvCfg -Raw
        if ($cfgText -match '(?m)^\s*home\s*=\s*(.+?)\s*$') { $existingHome = $Matches[1] }
    }
    $venvPythonPath = Join-Path $venvDir 'Scripts\python.exe'
    if ($env:OS -ne 'Windows_NT') { $venvPythonPath = Join-Path $venvDir 'bin/python3' }
    $reuseVenv = (Test-Path -LiteralPath $venvPythonPath) -and ($existingHome -ne '') -and
        ($existingHome.TrimEnd('\') -ieq $runtimeTarget.TrimEnd('\'))
    if ((Test-Path -LiteralPath $venvDir) -and (-not $reuseVenv)) {
        $baseNote = $existingHome
        if (-not $baseNote) { $baseNote = 'no readable pyvenv.cfg' }
        Write-Step "rebuilding .venv from the kit runtime (existing base interpreter: $baseNote)"
        Clear-LongPathTree -Path $venvDir
    }
    if (-not (Test-Path -LiteralPath $venvDir)) {
        Write-Step 'creating the virtual environment from the kit runtime'
        Invoke-Checked @($uv, 'venv', '--relocatable', '--python', $python, $venvDir) -Where $Root
    }
    $venvPython = Get-VenvPython -Root $Root
    # `uv pip install` and not `uv sync`: sync goes looking for the URLs recorded in
    # uv.lock, and with --offline it reads them out of uv's download cache - so a device
    # that has never downloaded anything fails there even with every wheel sitting in the
    # kit. pip install treats --find-links as the source of the packages themselves, which
    # is all an offline machine actually has.
    $installArgs = @($uv, 'pip', 'install', '--python', $venvPython, '--offline', '--no-index',
        '--find-links', $Kit.Wheels)
    Write-Step 'uv pip install --offline --no-index (kit wheels, no index)'
    Push-Location -LiteralPath $Root
    try {
        Invoke-Checked ($installArgs + @('-r', $Kit.Requirements)) -Where $Root
        # The project itself last: its editable build needs the [build-system] wheels the
        # kit carries, and that is the part no device can fetch without an index.
        Invoke-Checked ($installArgs + @('-e', $Root)) -Where $Root
        # Without this, the first `negi` run calls _ensure_project_installed(), which
        # runs `uv sync --frozen` and reaches for an index this device does not have.
        Invoke-Checked @($venvPython, (Join-Path $Root 'negi_bootstrap.py'), 'mark-installed') -Where $Root
    }
    finally { Pop-Location }
}

function Install-Environment {
    param([string]$uv, [string]$Root, [object]$Kit = $null)
    if ($Kit) {
        Install-OfflineEnvironment -Kit $Kit -Root $Root
        return
    }
    $pin = Get-ProjectPin -Root $Root
    if ($pin) {
        if (Test-ProjectPythonHealthy -Root $Root -Pin $pin) {
            Write-Step "reusing healthy Python $pin already in .venv (skipping uv python install)"
        } else {
            Install-ProjectPython -uv $uv -Pin $pin
        }
    }
    Push-Location -LiteralPath $Root
    try {
        Sync-ProjectEnvironment -uv $uv
        $venvPython = Get-VenvPython -Root $Root
        Invoke-Checked @($venvPython, (Join-Path $Root 'negi_bootstrap.py'), 'mark-installed') -Where $Root
    }
    finally {
        Pop-Location
    }
}

function Get-VenvPython {
    param([string]$Root)
    foreach ($candidate in @((Join-Path $Root '.venv\Scripts\python.exe'), (Join-Path $Root '.venv/bin/python'))) {
        if (Test-Path $candidate) { return $candidate }
    }
    Write-Error "[install] no interpreter inside $Root/.venv after uv sync"
}

function Get-ProjectWebPort {
    param([string]$Root)
    try {
        $config = Get-Content -LiteralPath (Join-Path $Root '.g3ku\config.json') -Raw | ConvertFrom-Json
        $port = [int](($config.web | Select-Object -ExpandProperty port -ErrorAction SilentlyContinue) 2>$null)
        if ($port -gt 0 -and $port -lt 65536) { return $port }
    }
    catch { }
    return 18790
}

function Find-UpdateRunnerPid {
    param([string]$Root)
    if ($env:NEGI_UPDATE_RUNNER_PID) {
        try { return [int]$env:NEGI_UPDATE_RUNNER_PID } catch { return 0 }
    }
    $process = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -like 'python*' -and $_.CommandLine -match 'g3ku\.update_apply|g3ku/update_apply\.py' -and
        $_.CommandLine.IndexOf($Root, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
    } | Select-Object -First 1
    if ($process) { return [int]$process.ProcessId }
    return 0
}

function Start-DeferredRollback {
    param([object]$Transaction, [int]$RunnerPid, [int]$Port, [string]$Ref)
    if (-not (Test-Path -LiteralPath $Transaction.rollback_helper)) {
        Write-Error '[install] update runner is active but the detached rollback helper is missing'
    }
    $Transaction.rollback_helper_started = $true
    $Transaction | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $Transaction.backup_dir 'manifest.json') -Encoding UTF8
    Write-TransactionRecord -Record $Transaction
    $arguments = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -Root "{1}" -WaitPid {2} -Port {3} -Ref "{4}"' -f `
        $Transaction.rollback_helper, $Transaction.Root, $RunnerPid, $Port, $Ref
    try {
        $started = Start-Process -FilePath 'powershell.exe' -ArgumentList $arguments `
            -WorkingDirectory $Transaction.Root -WindowStyle Hidden -PassThru
        if (-not $started) { throw 'Start-Process returned no process' }
    }
    catch {
        $Transaction.rollback_helper_started = $false
        $Transaction | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $Transaction.backup_dir 'manifest.json') -Encoding UTF8
        Write-TransactionRecord -Record $Transaction
        throw
    }
}

function Test-ProjectService {
    param([string]$Root)
    $port = Get-ProjectWebPort -Root $Root
    try {
        $status = Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/bootstrap/status" -TimeoutSec 3
        return [bool]($status.ok -and $null -ne $status.item)
    }
    catch { return $false }
}

function Invoke-TransactionalUpgrade {
    param([string]$Root, [string]$Source, [string]$Ref, [string]$Uv, [object]$Kit)
    Open-TransactionLock -Root $Root
    $activePath = Join-Path $Root '.g3ku\update-transaction.json'
    if (Test-Path -LiteralPath $activePath) {
        try { $active = Get-Content -LiteralPath $activePath -Raw | ConvertFrom-Json }
        catch {
            Close-TransactionLock
            Write-Error '[install] active update transaction is unreadable; recover it before starting another update'
        }
        if (@('prepared', 'rebuilding', 'rollback_pending') -contains [string]$active.status) {
            Close-TransactionLock
            Write-Error '[install] an unfinished update transaction exists; recover it before starting another update'
        }
    }
    $runnerPid = Find-UpdateRunnerPid -Root $Root
    if ($runnerPid -and -not (Test-Path -LiteralPath (Join-Path $Source 'packaging\complete-update-rollback.ps1'))) {
        Close-TransactionLock
        Write-Error '[install] cannot upgrade from an active Python runner without the detached rollback helper'
    }
    $port = Get-ProjectWebPort -Root $Root
    $serviceWasRunning = Test-ProjectService -Root $Root
    $serviceStopped = $false
    $transaction = $null
    $snapshotReady = $false
    try {
        Stop-ExistingRuntime -Root $Root
        $serviceStopped = $true
        $transaction = New-UpdateTransaction -Root $Root -Source $Source -Ref $Ref
        Protect-UpdateEnvironment -Transaction $transaction
        Assert-UpdateSnapshot -Transaction $transaction
        $snapshotReady = $true
        $transaction.snapshot_complete = $true
        $transaction.status = 'prepared'
        $transaction | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $transaction.backup_dir 'manifest.json') -Encoding UTF8
        Write-TransactionRecord -Record $transaction
        $transaction.status = 'rebuilding'
        $transaction | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $transaction.backup_dir 'manifest.json') -Encoding UTF8
        Write-TransactionRecord -Record $transaction
        Update-Code -Root $Root -Kit $Kit -Checkout $Source
        Install-Environment -uv $Uv -Root $Root -Kit $Kit
        Test-ProjectEnvironment -Root $Root -Uv $Uv
        Complete-UpdateTransaction -Transaction $transaction
        return $transaction
    }
    catch {
        if (-not $snapshotReady) {
            if ($null -ne $transaction) {
                $transaction.status = 'aborted'
                $transaction | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $transaction.backup_dir 'manifest.json') -Encoding UTF8
                Write-TransactionRecord -Record $transaction
            }
            Write-Step 'snapshot incomplete; original code and environment were not modified'
            Close-TransactionLock
            if ($serviceStopped -and $serviceWasRunning) {
                $entry = Join-Path $Root 'negi.cmd'
                if (Test-Path -LiteralPath $entry) {
                    Start-Process -FilePath $entry `
                        -ArgumentList "web --supervise --port $port" -WorkingDirectory $Root -WindowStyle Hidden | Out-Null
                }
                else {
                    Write-Step "previous service was running but $entry is missing; manual restart required"
                }
            }
            throw
        }
        if ($runnerPid) {
            $transaction.status = 'rollback_pending'
            $transaction | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $transaction.backup_dir 'manifest.json') -Encoding UTF8
            Write-TransactionRecord -Record $transaction
            Start-DeferredRollback -Transaction $transaction -RunnerPid $runnerPid `
                -Port $port -Ref $Ref
            Write-Step 'update runner is active; detached rollback will finish after runner exits'
        }
        else {
            Restore-UpdateTransaction -Root $Root -TransactionId $transaction.id
        }
        throw
    }
}

function Get-UserBinDir {
    return Join-Path $env:USERPROFILE '.local\bin'
}

function Get-TreeSizeBytes {
    param([string]$Path)
    # EstimatedSize and the uninstall dialog both need a real number; a .NET
    # stack walk stays in the seconds range on a 14k-file .venv, where
    # Get-ChildItem -Recurse | Measure-Object builds an object per file.
    if (Test-ConstrainedLanguage) {
        # The .NET stack walk uses non-core types the mode refuses; the cmdlet pipeline is
        # slower but legal. The number only feeds the uninstall dialog's size display.
        $sum = (Get-ChildItem -LiteralPath $Path -Recurse -File -Force -ErrorAction SilentlyContinue |
            Measure-Object -Property Length -Sum).Sum
        if ($sum) { return [int64]$sum }
        return 0
    }
    $total = 0
    $stack = New-Object 'System.Collections.Generic.Stack[string]'
    $stack.Push($Path)
    while ($stack.Count -gt 0) {
        $entries = @()
        try { $entries = [System.IO.Directory]::EnumerateFileSystemEntries($stack.Pop()) } catch { continue }
        foreach ($entry in $entries) {
            try {
                if ([System.IO.Directory]::Exists($entry)) { $stack.Push($entry) }
                else { $total += (New-Object System.IO.FileInfo($entry)).Length }
            } catch { }
        }
    }
    return $total
}

function Add-UserPathEntry {
    param([string]$Directory)
    # Returns $true only when this install is the one that added the entry, so
    # uninstall can take it back without touching a PATH the operator edited.
    $wanted = $Directory.TrimEnd('\')
    if (Test-ConstrainedLanguage) {
        # [Environment]::Get/SetEnvironmentVariable are non-core methods the mode refuses.
        # Read the raw (unexpanded) user PATH with reg.exe so %VAR% entries the operator
        # keeps are preserved verbatim, then write it back through the registry provider as
        # REG_EXPAND_SZ. The WM_SETTINGCHANGE broadcast .NET does is unavailable here, so
        # new terminals pick the entry up after a sign-out / Explorer restart.
        $current = ''
        $query = & reg.exe query 'HKCU\Environment' /v Path 2>$null
        foreach ($line in $query) {
            if ($line -match '^\s*Path\s+REG_(?:EXPAND_)?SZ\s+(.*)$') { $current = $Matches[1]; break }
        }
        $parts = @()
        if ($current) { $parts = @($current -split ';' | Where-Object { $_ }) }
        foreach ($part in $parts) {
            if ($part.TrimEnd('\') -ieq $wanted) { return $false }
        }
        Set-ItemProperty -Path 'HKCU:\Environment' -Name Path -Type ExpandString -Value (($parts + $wanted) -join ';')
        $env:Path = "$env:Path;$wanted"
        Write-Step 'PATH updated in the registry; open a new terminal after sign-out or restarting Explorer to pick it up'
        return $true
    }
    $current = [Environment]::GetEnvironmentVariable('Path', 'User')
    $parts = @()
    if ($current) { $parts = @($current -split ';' | Where-Object { $_ }) }
    foreach ($part in $parts) {
        if ($part.TrimEnd('\') -ieq $wanted) { return $false }
    }
    # .NET broadcasts WM_SETTINGCHANGE here, so terminals opened from Explorer
    # later pick the entry up without a sign-out.
    [Environment]::SetEnvironmentVariable('Path', (($parts + $wanted) -join ';'), 'User')
    $env:Path = "$env:Path;$wanted"
    return $true
}

function Write-InstallPointer {
    param([string]$Root, [bool]$PathEntryAdded, [string]$BinDir)
    New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
    $payload = [ordered]@{
        version          = $Ref
        root             = $Root
        bin_dir          = $BinDir
        path_entry_added = $PathEntryAdded
        installed_at     = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    } | ConvertTo-Json
    Set-Content -LiteralPath (Join-Path $StateDir 'install-root.json') -Value $payload -Encoding UTF8
    Set-Content -LiteralPath (Join-Path $BinDir 'negi-root.cmd') -Value "@echo off`r`nset `"G3KU_HOME=$Root`"" -Encoding ASCII
}

function Install-EntryPoint {
    param([string]$Root)
    $bin = Get-UserBinDir
    New-Item -ItemType Directory -Force -Path $bin | Out-Null
    $stub = Join-Path $bin 'negi.cmd'
    $stubBody = @'
@echo off
setlocal
if not defined G3KU_HOME if exist "%~dp0negi-root.cmd" call "%~dp0negi-root.cmd"
if not defined G3KU_HOME goto :noroot
if not exist "%G3KU_HOME%\negi.cmd" goto :nocmd
call "%G3KU_HOME%\negi.cmd" %*
exit /b %ERRORLEVEL%
:nocmd
echo [negi] %G3KU_HOME%\negi.cmd is missing. Run install.ps1 again to restore the entry scripts.
exit /b 1
:noroot
echo [negi] Negi install root is unknown. Set G3KU_HOME to the Negi folder, or run install.ps1 again.
exit /b 1
'@
    Set-Content -LiteralPath $stub -Value $stubBody -Encoding ASCII
    $added = $false
    if (-not $NoPath) { $added = Add-UserPathEntry -Directory $bin }
    Write-InstallPointer -Root $Root -PathEntryAdded $added -BinDir $bin
    $resolved = Get-Command negi -ErrorAction SilentlyContinue
    if ($resolved) {
        Write-Step "command ready: negi -> $($resolved.Source)"
    }
    elseif ($NoPath) {
        Write-Step "stub written to $stub (-NoPath: PATH untouched; add $bin yourself)"
    }
    else {
        Write-Step "stub written to $stub but $bin is not reachable in this session; open a new terminal, or add it to PATH"
    }
}

function Copy-NegiIcon {
    param([string]$Root)
    # The tracked favicon is already a square multi-size .ico, so no image
    # conversion happens at install time. It lives under LOCALAPPDATA because
    # -Upgrade merges top-level entries over the project root.
    $source = Join-Path $Root 'g3ku\web\frontend\favicon.ico'
    if (-not (Test-Path $source)) { return $null }
    New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
    $target = Join-Path $StateDir 'negi.ico'
    Copy-Item -LiteralPath $source -Destination $target -Force
    return $target
}

function Register-NegiAutostart {
    param([string]$Root)
    # Only a fresh install registers autostart: an upgrade must not touch a system
    # registration behind the operator's back. The Python side owns the registration
    # shape (same value the settings checkbox writes), so this is a call, not a second
    # implementation. A failure here never fails the install - autostart is a
    # convenience, a broken environment is the incident.
    $python = Join-Path $Root '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python)) {
        Write-Step 'autostart skipped: no venv python under this root'
        return
    }
    $output = & $python -m g3ku autostart on 2>&1
    if ($LASTEXITCODE -eq 0) {
        Write-Step 'autostart: registered for this user logon'
    }
    else {
        Write-Step ('autostart not registered: ' + (($output | Out-String).Trim()))
    }
}

function Install-DesktopIcons {
    param([string]$Root, [string]$IconPath)
    if (Test-ConstrainedLanguage) {
        # Shortcuts need [Environment]::GetFolderPath and the WScript.Shell COM object,
        # both refused by the mode. Skip them explicitly: the service still starts and the
        # negi command still works; the operator can pin a shortcut to negi.cmd by hand.
        Write-Step 'shortcuts skipped (ConstrainedLanguage refuses COM); start Negi with the negi command or start-negi.cmd'
        return
    }
    $vbs = Join-Path $Root 'negi-start.vbs'
    $wscript = Join-Path $env:SystemRoot 'System32\wscript.exe'
    $useVbs = (Test-Path -LiteralPath $vbs) -and (Test-Path -LiteralPath $wscript)
    $targets = @()
    $desktop = [Environment]::GetFolderPath('Desktop')
    if ($desktop) { $targets += (Join-Path $desktop "$AppDisplayName.lnk") }
    $programs = [Environment]::GetFolderPath('Programs')
    if ($programs) { $targets += (Join-Path $programs "$AppDisplayName.lnk") }
    $shell = New-Object -ComObject WScript.Shell
    foreach ($target in $targets) {
        $link = $shell.CreateShortcut($target)
        if ($useVbs) {
            # wscript is a GUI host and the VBS runs negi.cmd with window style 0:
            # no console flash, and the full venv->py->python fallback chain runs
            # even when the venv interpreter itself is broken.
            $link.TargetPath = $wscript
            $link.Arguments = """$vbs"" start"
        }
        else {
            $link.TargetPath = Join-Path $Root 'negi.cmd'
            $link.Arguments = 'start'
        }
        $link.WorkingDirectory = $Root
        $link.Description = 'Start Negi and open the browser'
        if ($IconPath) { $link.IconLocation = "$IconPath,0" }
        $link.Save()
        Write-Step "shortcut: $target"
    }
}

function Get-RegistryLocation {
    param([string]$Path)
    # A `*_is1` key without InstallLocation is malformed but real; under
    # StrictMode the missing property is a terminating error, not $null.
    try {
        $value = (Get-ItemProperty -LiteralPath $Path -Name InstallLocation -ErrorAction SilentlyContinue).InstallLocation
    }
    catch {
        return ''
    }
    if ($value) { return [string]$value }
    return ''
}

function Get-SetupExeOwner {
    param([string]$Root)
    # Inno Setup registers its uninstall key as '<AppId>_is1' and stores the chosen
    # folder in InstallLocation. A row like that means the setup program owns how
    # this install is uninstalled, so this script must not add a second row named
    # 'Negi' pointing at uninstall.ps1: two rows for one install, removing it two
    # different ways, is worse than either one alone.
    $parent = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall'
    if (-not (Test-Path -LiteralPath $parent)) { return '' }
    $wanted = $Root.TrimEnd('\')
    foreach ($entry in (Get-ChildItem -LiteralPath $parent -ErrorAction SilentlyContinue)) {
        if ($entry.PSChildName -notlike '*_is1') { continue }
        $location = Get-RegistryLocation -Path $entry.PSPath
        if ($location -and ($location.TrimEnd('\') -ieq $wanted)) { return $entry.PSChildName }
    }
    return ''
}

function Write-UninstallRegistryEntry {
    param([string]$Root, [string]$IconPath)
    $sizeBytes = Get-TreeSizeBytes -Path $Root
    $uninstaller = Join-Path $Root 'uninstall.ps1'
    $fields = [ordered]@{
        DisplayName     = $AppDisplayName
        DisplayVersion  = $Ref.TrimStart('v')
        Publisher       = $RepoOwner
        InstallLocation = $Root
        UninstallString = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$uninstaller`""
        EstimatedSize   = [int][math]::Round($sizeBytes / 1KB)
        NoModify        = 1
        NoRepair        = 1
        URLInfoAbout    = "https://github.com/$RepoOwner/$RepoName"
    }
    if ($IconPath) { $fields['DisplayIcon'] = "$IconPath,0" }
    if (-not (Test-Path $UninstallKey)) { New-Item -Path $UninstallKey -Force | Out-Null }
    foreach ($name in $fields.Keys) {
        Set-ItemProperty -Path $UninstallKey -Name $name -Value $fields[$name]
    }
    Write-Step "installed apps entry: $AppDisplayName ($([math]::Round($sizeBytes / 1MB, 1)) MB)"
}

if ($RollbackTransaction) {
    Restore-UpdateTransaction -Root $Dir -TransactionId $RollbackTransaction
    Write-Step "rollback complete: $RollbackTransaction"
    exit 0
}

Write-Step "target directory: $Dir"
if ($Mirror) {
    $env:UV_DEFAULT_INDEX = $PyPiMirror
    $env:UV_PYTHON_INSTALL_MIRROR = $PythonMirror
    Write-Step "mirror mode: index=$PyPiMirror python=$PythonMirror"
}
# PowerShell variable names are case-insensitive: a local spelled $kit is the same
# variable as the -Kit parameter, and assigning it there silently un-installs the kit
# argument (the first probe ran the online lane with -Kit pointing at a real kit).
$resolvedKit = $null
$kitStage = ''
if ($Kit) {
    $kitStage = Join-Path ([System.IO.Path]::GetTempPath()) ('negi-kit-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $kitStage | Out-Null
    $resolvedKit = Resolve-OfflineKit -KitArg $Kit -RefValue $Ref -RefExplicit:($PSBoundParameters.ContainsKey('Ref')) -StageRoot $kitStage
    # Persist uv before Ensure-Uv, or a device without uv would be sent to astral.sh -
    # the one network call an offline install must not make.
    if (-not (Get-UvCommand)) { $null = Install-BundledUv -Path $resolvedKit.Uv }
}
$uv = Ensure-Uv
if ($Upgrade -and -not (Test-Path -LiteralPath (Join-Path $Dir '.git'))) {
    $upgradeStage = Join-Path ([System.IO.Path]::GetTempPath()) ('negi-upgrade-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $upgradeStage | Out-Null
    try {
        $checkout = Get-CheckoutStage -StageRoot $upgradeStage -Archive:(-not $Kit) -Kit $resolvedKit
        Invoke-TransactionalUpgrade -Root $Dir -Source $checkout -Ref $Ref -Uv $uv -Kit $resolvedKit
    }
    finally {
        Clear-LongPathTree -Path $upgradeStage
    }
}
else {
    Update-Code -Root $Dir -Kit $resolvedKit
    Install-Environment -uv $uv -Root $Dir -Kit $resolvedKit
    Test-ProjectEnvironment -Root $Dir -Uv $uv
}
Install-Ripgrep -Kit $resolvedKit
Invoke-LocalEdits -From $Dir -Root $Dir -Arguments @('record', '--root', $Dir, '--ref', $Ref, '--data-root', (Join-Path $Dir '.g3ku'))
Clear-LongPathTree -Path $kitStage

# The entry surface (command stub, user PATH, shortcuts, uninstall registry entry) is
# install-time work. An upgrade only swaps code and syncs the environment; refreshing the
# entry surface on every upgrade is what dragged .NET/COM calls into the update path (fatal
# under ConstrainedLanguage) and rewrote operator-owned registrations behind their back.
# First install always runs it; -RefreshEntrySurface opts an upgrade back in for a manual
# full refresh. Register-NegiAutostart stays install-only even on a refresh.
if ((-not $Upgrade) -or $RefreshEntrySurface) {
    $icon = Copy-NegiIcon -Root $Dir
    Install-EntryPoint -Root $Dir
    if (-not $NoShortcut) { Install-DesktopIcons -Root $Dir -IconPath $icon }
    if (-not $Upgrade) { Register-NegiAutostart -Root $Dir }
    $setupExeOwner = Get-SetupExeOwner -Root $Dir
    if ($setupExeOwner) {
        # The setup program's row already describes this folder. Retire the row an older
        # install.ps1 wrote for it, but only when that row really points here - a device
        # that also keeps a script-installed copy elsewhere must not lose its entry.
        $legacyLocation = ''
        if (Test-Path -LiteralPath $UninstallKey) {
            $legacyLocation = Get-RegistryLocation -Path $UninstallKey
        }
        if ($legacyLocation -and ($legacyLocation.TrimEnd('\') -ieq $Dir.TrimEnd('\'))) {
            Remove-Item -LiteralPath $UninstallKey -Recurse -Force
            Write-Step "installed-apps row for this folder retired; $setupExeOwner owns uninstalling now"
        }
        else {
            Write-Step "installed apps entry: left to $setupExeOwner"
        }
    }
    elseif ($NoUninstallEntry) {
        # The setup program owns the Add/Remove Programs entry when it drives this
        # script; writing both would show two "Negi" rows that uninstall differently.
        Write-Step 'installed-apps entry skipped (-NoUninstallEntry; the setup program owns it)'
    }
    else {
        Write-UninstallRegistryEntry -Root $Dir -IconPath $icon
    }
    Write-Step 'from any terminal now on: negi'
}
else {
    Write-Step 'upgrade: entry surface left as installed (-RefreshEntrySurface refreshes stub/PATH/shortcuts/uninstall entry)'
}

if ($NoStart) {
    Write-Step "environment ready at $Dir (-NoStart: web not launched)"
    exit 0
}

Write-Step 'launching Negi web (first run asks for the project password in the browser)'
$python = Get-VenvPython -Root $Dir
$saved = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
Push-Location -LiteralPath $Dir
try {
    # No pipeline here: the server keeps the console attached so its live output
    # and clickable URL banner reach the terminal unmodified.
    & $python negi_bootstrap.py web
}
finally {
    $ErrorActionPreference = $saved
    Pop-Location
}
exit ([int]$LASTEXITCODE)
