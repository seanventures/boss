<#
.SYNOPSIS
  Install BOSS Community on Windows (Docker Desktop), from PowerShell.

.DESCRIPTION
  BOSS runs in Linux containers. On Windows, Docker Desktop provides them, the way it does on a
  Mac; no Linux distribution is installed. This script checks the machine, starts Docker Desktop,
  and runs the same installer as Linux and macOS (install.sh) with Git for Windows' bash and
  BOSS's Windows host layer (scripts/install/windows/env.sh). See docs/community/WINDOWS.md.

  Every argument is passed to install.sh (--help lists them). Without --dir, BOSS installs into
  %USERPROFILE%\boss: outside OneDrive, whose sync would upload the install's private .env.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\install.ps1
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\install.ps1 --dir D:\boss --no-web
#>
$ErrorActionPreference = 'Stop'
$InstallArgs = @($args)

function Write-Step([string]$Text) { Write-Host "==> $Text" -ForegroundColor Cyan }
function Write-Ok([string]$Text) { Write-Host "  ok  $Text" -ForegroundColor Green }
function Write-Note([string]$Text) { Write-Host "  !   $Text" -ForegroundColor Yellow }
function Stop-Install([string]$Text) { Write-Host "  x   $Text" -ForegroundColor Red; exit 1 }

# ---- Git for Windows (bash, git, curl, OpenSSL) --------------------------------------------
function Find-GitBash {
  $candidates = @()
  $git = Get-Command git.exe -ErrorAction SilentlyContinue
  if ($git) {
    # ...\Git\cmd\git.exe or ...\Git\mingw64\bin\git.exe -> ...\Git\bin\bash.exe
    $root = Split-Path (Split-Path $git.Source -Parent) -Parent
    $candidates += (Join-Path $root 'bin\bash.exe')
    $candidates += (Join-Path (Split-Path $root -Parent) 'bin\bash.exe')
  }
  $candidates += "$env:ProgramFiles\Git\bin\bash.exe"
  $candidates += "$env:LOCALAPPDATA\Programs\Git\bin\bash.exe"
  foreach ($c in $candidates) { if ($c -and (Test-Path -LiteralPath $c)) { return (Resolve-Path -LiteralPath $c).Path } }
  return $null
}

# ---- Docker Desktop -------------------------------------------------------------------------
function Test-DockerEngine {
  $out = & docker info --format '{{.ServerVersion}}|{{.NCPU}}' 2>$null
  return ($LASTEXITCODE -eq 0 -and $out -and $out -notmatch '\|0$')
}

# Docker Desktop keeps Unix-domain sockets under %LOCALAPPDATA%. After an unclean stop, Windows can
# refuse to delete them ("The file cannot be accessed by the system"), and Docker Desktop then
# quits at start with "listening on unix://...: remove ...". Only while Docker Desktop is stopped,
# move a folder holding such a socket aside; Docker Desktop creates it again.
function Repair-DockerSockets {
  $running = Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -in @('Docker Desktop', 'com.docker.backend') }
  if ($running) { return }
  $stamp = Get-Date -Format yyyyMMddHHmmss
  foreach ($dir in @("$env:LOCALAPPDATA\Docker\run", "$env:LOCALAPPDATA\docker-secrets-engine")) {
    if (-not (Test-Path -LiteralPath $dir)) { continue }
    $stuck = $false
    foreach ($sock in (Get-ChildItem -LiteralPath $dir -Force -Attributes ReparsePoint -ErrorAction SilentlyContinue)) {
      try { [System.IO.File]::Delete($sock.FullName) } catch { $stuck = $true }
    }
    if ($stuck) {
      $leaf = Split-Path $dir -Leaf
      Rename-Item -LiteralPath $dir -NewName "$leaf.stale-$stamp"
      Write-Note "Moved aside a Docker Desktop socket Windows could not delete: $dir"
    }
  }
}

function Start-DockerDesktop {
  if (Test-DockerEngine) { return }
  $exe = "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"
  if (-not (Test-Path -LiteralPath $exe)) {
    Stop-Install "Docker Desktop is not installed. Install it (winget install Docker.DockerDesktop), start it once, then run this again."
  }
  Repair-DockerSockets
  Write-Host '  Starting Docker Desktop (this can take a minute)...'
  Start-Process -FilePath $exe | Out-Null
  $deadline = (Get-Date).AddMinutes(4)
  while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 5
    if (Test-DockerEngine) { return }
  }
  Stop-Install "Docker Desktop did not start within 4 minutes. Open it, fix what it reports, then run this again."
}

# ---- PATH -----------------------------------------------------------------------------------
function Add-UserPath([string]$Dir) {
  $current = [Environment]::GetEnvironmentVariable('Path', 'User')
  $parts = @()
  if ($current) { $parts = $current -split ';' | Where-Object { $_ } }
  if ($parts -contains $Dir) { return $false }
  [Environment]::SetEnvironmentVariable('Path', (($parts + $Dir) -join ';'), 'User')
  $env:Path = "$env:Path;$Dir"
  return $true
}

function ConvertTo-GitBashPath([string]$Path) {
  $full = [System.IO.Path]::GetFullPath($Path)
  if ($full -match '^([A-Za-z]):\\(.*)$') {
    return '/' + $Matches[1].ToLower() + '/' + ($Matches[2] -replace '\\', '/')
  }
  return ($full -replace '\\', '/')
}

# ---- preflight ------------------------------------------------------------------------------
Write-Step 'Checking this Windows machine'
if (-not [Environment]::Is64BitOperatingSystem) { Stop-Install 'BOSS needs 64-bit Windows.' }

$bash = Find-GitBash
if (-not $bash) { Stop-Install 'Git for Windows is missing. Install it (winget install Git.Git), open a new PowerShell, then run this again.' }
Write-Ok "Git Bash: $bash"

$python = $null
foreach ($name in @('python.exe', 'python3.exe')) {
  foreach ($cmd in @(Get-Command $name -All -ErrorAction SilentlyContinue)) {
    if ($cmd.Source -like '*\WindowsApps\*') { continue }
    & $cmd.Source -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>$null
    if ($LASTEXITCODE -eq 0) { $python = $cmd.Source; break }
  }
  if ($python) { break }
}
if (-not $python -and (Get-Command py.exe -ErrorAction SilentlyContinue)) {
  $python = (& py.exe -3 -c 'import sys; print(sys.executable)' 2>$null)
}
if (-not $python) { Stop-Install 'Python 3.9 or newer is missing. Install it (winget install Python.Python.3.12; the Microsoft Store alias does not count), then run this again.' }
Write-Ok "Python: $python"

if (-not (Get-Command docker.exe -ErrorAction SilentlyContinue) -and (Test-Path "$env:ProgramFiles\Docker\Docker\resources\bin\docker.exe")) {
  $env:Path = "$env:ProgramFiles\Docker\Docker\resources\bin;$env:Path"
}
Start-DockerDesktop
# Say Docker's memory in GB, and say it before the long install when it is too little to build
# with agents (host_sizing.py: about 8 GB to run, 10 GB to build). With the WSL 2 backend, Windows
# gives Docker half the machine's memory by default, so a 16 GB laptop gets about 8 GB.
$dockerInfo = @((& docker info --format '{{.ServerVersion}}|{{.NCPU}}|{{.MemTotal}}' 2>$null) -split '\|')
$memGb = $null
if ($dockerInfo.Count -ge 3 -and $dockerInfo[2] -match '^\d+$') { $memGb = [math]::Round([double]$dockerInfo[2] / 1GB, 1) }
if ($null -ne $memGb) {
  Write-Ok ("Docker Desktop: engine {0}, {1} CPUs, {2} GB of memory" -f $dockerInfo[0], $dockerInfo[1], $memGb)
  if ($memGb -lt 9.5) {
    Write-Note "Docker has $memGb GB of memory. BOSS needs about 8 GB to run and 10 GB to build apps with agents (16 GB recommended)."
    Write-Note "To give Docker more: put these two lines in $env:USERPROFILE\.wslconfig :  [wsl2]  and  memory=12GB"
    Write-Note "then run  wsl --shutdown , start Docker Desktop again, and run this installer again. See docs/community/WINDOWS.md."
  }
} else {
  Write-Ok 'Docker Desktop: engine running'
}

# ---- where -----------------------------------------------------------------------------------
# install.sh gets the directory as a Git Bash path (/c/Users/...).
$installDir = $null
for ($i = 0; $i -lt $InstallArgs.Count; $i++) {
  $a = [string]$InstallArgs[$i]
  if ($a -eq '--dir' -and ($i + 1) -lt $InstallArgs.Count) {
    $installDir = [System.IO.Path]::GetFullPath([string]$InstallArgs[$i + 1])
    $InstallArgs[$i + 1] = ConvertTo-GitBashPath $installDir
  } elseif ($a -like '--dir=*') {
    $installDir = [System.IO.Path]::GetFullPath($a.Substring(6))
    $InstallArgs[$i] = '--dir=' + (ConvertTo-GitBashPath $installDir)
  }
}
if (-not $installDir) {
  $installDir = Join-Path $env:USERPROFILE 'boss'
  $InstallArgs = @('--dir', (ConvertTo-GitBashPath $installDir)) + $InstallArgs
}
Write-Ok "Install directory: $installDir"
foreach ($root in @($env:OneDrive, $env:OneDriveConsumer, $env:OneDriveCommercial)) {
  if ($root -and $installDir.StartsWith($root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
    Write-Note 'This directory is inside OneDrive, which would upload the install''s private .env. Prefer --dir outside OneDrive.'
    break
  }
}

$bin = Join-Path $env:USERPROFILE '.local\bin'
if (Add-UserPath $bin) { Write-Ok "Added $bin to your user PATH (new terminals see it; this one already does)" }

# ---- install ----------------------------------------------------------------------------------
Write-Step 'Running the BOSS installer with Git Bash'
$installer = ConvertTo-GitBashPath (Join-Path $PSScriptRoot 'install.sh')
& $bash $installer @InstallArgs
exit $LASTEXITCODE
