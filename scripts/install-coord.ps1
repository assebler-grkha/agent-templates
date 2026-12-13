param(
  [string]$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")),
  [string]$DbPath = "",
  [switch]$NoConfig,
  [switch]$NoOpen
)

$ErrorActionPreference = "Stop"
$runtimeRoot = Join-Path $env:USERPROFILE ".agent-templates"
$coordRuntime = Join-Path $runtimeRoot "tools\coord"
$sourceRuntime = Join-Path $RepoRoot "tools\coord"
$openCodeSource = Join-Path $RepoRoot "plugins\opencode"
$openCodeConfig = if ($env:OPENCODE_CONFIG_DIR) { $env:OPENCODE_CONFIG_DIR } else {
  Join-Path $env:USERPROFILE ".config\opencode"
}

New-Item -ItemType Directory -Path $coordRuntime -Force | Out-Null
foreach ($file in @('cli.py', 'coordd.py', 'coord_mcp.py', 'core.py', 'workflow.py', 'schema.sql', 'panel')) {
  Copy-Item -LiteralPath (Join-Path $sourceRuntime $file) -Destination $coordRuntime -Recurse -Force
}

if ($DbPath) {
  $coordState = if ($env:COORD_RUNTIME_DIR) { $env:COORD_RUNTIME_DIR } else { Join-Path $runtimeRoot "coord" }
  New-Item -ItemType Directory -Path $coordState -Force | Out-Null
  $absoluteDb = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DbPath)
  Set-Content -LiteralPath (Join-Path $coordState 'db-path.txt') -Value $absoluteDb -Encoding utf8
}

if (-not $NoConfig) {
  $plugins = Join-Path $openCodeConfig 'plugins'
  $agents = Join-Path $openCodeConfig 'agents'
  New-Item -ItemType Directory -Path $plugins, $agents -Force | Out-Null
  Copy-Item -LiteralPath (Join-Path $openCodeSource 'coord.ts') -Destination $plugins -Force
  Get-ChildItem -LiteralPath (Join-Path $openCodeSource 'agents') -Filter 'coord-*.md' -File | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $agents -Force
  }
}

if (-not $NoOpen) {
  & python (Join-Path $coordRuntime 'cli.py') start | Out-Null
  if ($LASTEXITCODE -ne 0) { throw 'Coord daemon failed to start' }
}

Write-Host 'Coord installed. Reload OpenCode and select coord-coordinator in a primary session.'
