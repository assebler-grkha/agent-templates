param(
  [string]$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")),
  [string]$DbPath = "",
  [string]$PythonExe = "python",
  [switch]$NoConfig,
  [switch]$NoOpen
)

$ErrorActionPreference = "Stop"
$runtimeRoot = Join-Path $env:USERPROFILE ".agent-templates"
$coordRuntime = Join-Path $runtimeRoot "tools\coord"
$sourceRuntime = Join-Path $RepoRoot "tools\coord"
$daemonFiles = @(
  'coordd.py', 'core.py', 'workflow.py', 'workspaces.py', 'worktrees.py', 'schema.sql',
  'integration_queue.py', 'task_context.py', 'acceptance.py', 'conflicts.py',
  'scheduling.py', 'budgets.py', 'dashboard.py', 'decisions.py', 'experience.py',
  'resources.py', 'resource_gc.py', 'roles.py', 'desktop_api.py',
  'desktop_roles.py', 'desktop_resources.py', 'desktop_workspaces.py',
  'desktop_knowledge.py', 'desktop_settings.py', 'integration_preview.py',
  'templates.py', 'project_rules.py'
)
$openCodeSource = Join-Path $RepoRoot "plugins\opencode"
$openCodeConfig = if ($env:OPENCODE_CONFIG_DIR) { $env:OPENCODE_CONFIG_DIR } else {
  Join-Path $env:USERPROFILE ".config\opencode"
}
$coordState = if ($env:COORD_RUNTIME_DIR) { $env:COORD_RUNTIME_DIR } else { Join-Path $runtimeRoot "coord" }
$runtimeFile = Join-Path $coordState 'runtime.json'
$absoluteDb = if ($DbPath) { $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DbPath) }
$envDb = $env:COORD_DB
if ($absoluteDb -and $envDb -and $absoluteDb -ne $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($envDb)) {
  throw 'The requested -DbPath conflicts with the database path set in the environment.'
}

function Get-DaemonFileDigest([string]$Path) {
  $hash = [Security.Cryptography.SHA256]::Create()
  $stream = [IO.File]::OpenRead($Path)
  try { [Convert]::ToBase64String($hash.ComputeHash($stream)) }
  finally { $stream.Dispose(); $hash.Dispose() }
}

if (Test-Path -LiteralPath $runtimeFile) {
  $runtime = Get-Content -Raw -LiteralPath $runtimeFile | ConvertFrom-Json
  $listener = Get-NetTCPConnection -LocalPort ([int]$runtime.port) -State Listen -ErrorAction SilentlyContinue
  if ($listener) {
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:$($runtime.port)/health" -TimeoutSec 3
    $legacy = $health.version -eq '1' -and -not $health.pid -and -not $health.workflow_protocol
    if (-not $health.ok -or $runtime.pid -notin $listener.OwningProcess -or
        (-not $legacy -and ($health.pid -ne $runtime.pid -or -not $health.workflow_protocol))) {
      throw 'The Coord runtime does not match the service on its port. Installation was stopped before replacing files.'
    }
    $sourceJson = & $PythonExe -B -c 'import json, sys; sys.path.insert(0, sys.argv[1]); import coordd; print(json.dumps(dict(protocol=coordd.WORKFLOW_PROTOCOL, db=str(coordd.resolve_db_path().resolve()))))' $sourceRuntime
    if ($LASTEXITCODE -ne 0) { throw 'Could not read the Coord protocol from source' }
    $sourceConfig = $sourceJson | ConvertFrom-Json
    $desiredDb = if ($absoluteDb) { $absoluteDb } else { $sourceConfig.db }
    $daemonFilesChanged = $false
    foreach ($file in $daemonFiles) {
      $installedFile = Join-Path $coordRuntime $file
      if (-not (Test-Path -LiteralPath $installedFile) -or
          (Get-DaemonFileDigest $installedFile) -ne (Get-DaemonFileDigest (Join-Path $sourceRuntime $file))) {
        $daemonFilesChanged = $true
        break
      }
    }
    if ($health.workflow_protocol -ne [int]$sourceConfig.protocol -or $daemonFilesChanged -or
        [IO.Path]::GetFullPath($runtime.db) -ne $desiredDb) {
      if ($NoOpen) { throw 'Run install-coord.ps1 without -NoOpen to replace the running Coord service.' }
      $running = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + [int]$runtime.pid)
      $daemonPath = Join-Path $coordRuntime 'coordd.py'
      if (-not $running.CommandLine -or -not $running.CommandLine.Contains('--foreground') -or
          $running.CommandLine.IndexOf($daemonPath, [StringComparison]::OrdinalIgnoreCase) -lt 0) {
        throw 'Could not verify the installed Coord process. Installation was stopped before replacing files.'
      }
      $checkActive = @'
import sqlite3, sys
from pathlib import Path
with sqlite3.connect(Path(sys.argv[1]).as_uri() + '?mode=ro', uri=True) as db:
    tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    workflow = 'coord_workflow_tasks' in tables and db.execute(
        "SELECT 1 FROM coord_workflow_tasks WHERE status NOT IN ('accepted','cancelled') LIMIT 1"
    ).fetchone()
    legacy = 'coord_tasks' in tables and db.execute(
        "SELECT 1 FROM coord_tasks WHERE status IN ('claimed','running') LIMIT 1"
    ).fetchone()
    sys.exit(1 if workflow or legacy else 0)
'@
      $checkActive | & $PythonExe -B - $runtime.db
      if ($LASTEXITCODE -ne 0) { throw 'Could not establish that Coord is idle. Finish active tasks before installing the update.' }
      $process = Get-Process -Id $runtime.pid
      Stop-Process -InputObject $process
      if (-not $process.WaitForExit(5000)) { throw 'The previous Coord service did not exit' }
    }
  }
}

New-Item -ItemType Directory -Path $coordRuntime -Force | Out-Null
foreach ($file in ($daemonFiles + @('cli.py', 'coord_mcp.py', 'panel'))) {
  Copy-Item -LiteralPath (Join-Path $sourceRuntime $file) -Destination $coordRuntime -Recurse -Force
}

if ($DbPath) {
  New-Item -ItemType Directory -Path $coordState -Force | Out-Null
  Set-Content -LiteralPath (Join-Path $coordState 'db-path.txt') -Value $absoluteDb -Encoding utf8
}

if (-not $NoOpen) {
  & $PythonExe (Join-Path $coordRuntime 'cli.py') start | Out-Null
  if ($LASTEXITCODE -ne 0) { throw 'Coord daemon failed to start' }
}

if (-not $NoConfig) {
  $plugins = Join-Path $openCodeConfig 'plugins'
  $agents = Join-Path $openCodeConfig 'agents'
  New-Item -ItemType Directory -Path $plugins, $agents -Force | Out-Null
  & $PythonExe -B (Join-Path $RepoRoot 'scripts\coord_desktop.py') --repo $RepoRoot --runtime $runtimeRoot --config $openCodeConfig
  if ($LASTEXITCODE -ne 0) { throw 'Coord Desktop installation failed' }
  Get-ChildItem -LiteralPath (Join-Path $openCodeSource 'agents') -Filter 'coord-*.md' -File | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $agents -Force
  }
}

Write-Host 'Coord installed. Reload OpenCode and select coord-coordinator in a primary session.'
