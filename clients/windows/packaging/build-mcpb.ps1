<#
.SYNOPSIS
  Build the Freefall for Claude extension (.mcpb) for Claude Desktop on Windows x64.

.DESCRIPTION
  1. build-msi.ps1 -StageOnly: the client and the bundled brain (embeddable
     Python, hash-locked wheels), with all of its checks.
  2. The extension folder: manifest.json (version filled in), server\index.js,
     icon.png, LICENSE and runtime\ (the stage folder), plus the test app
     (freefall-fixture.exe) next to the client for freefall_selftest.
  3. A check: the extension is started as Claude Desktop starts it, with the
     default switches, and must answer over MCP with its seven tools and
     refuse every mode but dry-run (mcpb\check_mcpb.py).
  4. mcpb pack (pinned @anthropic-ai/mcpb) validates the manifest and writes
     out\freefall-claude-<version>.mcpb.

.EXAMPLE
  pwsh clients/windows/packaging/build-mcpb.ps1 -HostPython python -Version 0.9.0
#>
param(
  [string] $HostPython = "python",
  [ValidatePattern('^\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?$')] [string] $Version = "0.9.0",
  [string] $McpbVersion = "2.1.2"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Here = $PSScriptRoot
$Root = (Resolve-Path -LiteralPath (Join-Path $Here "..\..\..")).Path
$Out = Join-Path $Here "out"
$Stage = Join-Path $Out "stage"
$Ext = Join-Path $Out "freefall-claude"
$Src = Join-Path $Here "mcpb"

Write-Host "== client and brain (build-msi.ps1 -StageOnly)"
& (Join-Path $Here "build-msi.ps1") -HostPython $HostPython -StageOnly
if (-not (Test-Path -LiteralPath (Join-Path $Stage "brain\python\python.exe"))) { throw "the stage has no bundled Python" }

Write-Host "== extension folder"
if (Test-Path -LiteralPath $Ext) { Remove-Item -LiteralPath $Ext -Recurse -Force }
New-Item -ItemType Directory -Force -Path (Join-Path $Ext "server"), (Join-Path $Ext "runtime") | Out-Null
$Manifest = [IO.File]::ReadAllText((Join-Path $Src "manifest.json")).Replace("@VERSION@", $Version).Replace("@PLATFORM@", "win32")
[IO.File]::WriteAllText((Join-Path $Ext "manifest.json"), $Manifest, (New-Object Text.UTF8Encoding $false))
Copy-Item -LiteralPath (Join-Path $Src "server\index.js") -Destination (Join-Path $Ext "server")
Copy-Item -LiteralPath (Join-Path $Src "icon.png") -Destination $Ext
Copy-Item -LiteralPath (Join-Path $Root "LICENSE") -Destination $Ext
Copy-Item -LiteralPath (Join-Path $Stage "bin") -Destination (Join-Path $Ext "runtime") -Recurse
Copy-Item -LiteralPath (Join-Path $Stage "brain") -Destination (Join-Path $Ext "runtime") -Recurse
cargo build --locked --release --manifest-path (Join-Path $Root "clients\Cargo.toml") -p freefall-windows --bin freefall-fixture
if ($LASTEXITCODE -ne 0) { throw "cargo build of the test app failed" }
Copy-Item -LiteralPath (Join-Path $Root "clients\target\release\freefall-fixture.exe") -Destination (Join-Path $Ext "runtime\bin")
# The floating capsule (drawn with Pillow on the bundled Python).
New-Item -ItemType Directory -Force -Path (Join-Path $Ext "runtime\overlay") | Out-Null
Copy-Item -LiteralPath (Join-Path $Here "overlay\freefall_overlay_win.py") -Destination (Join-Path $Ext "runtime\overlay")

Write-Host "== check: start it as Claude Desktop does"
& (Join-Path $Ext "runtime\brain\python\python.exe") -I -B (Join-Path $Src "check_mcpb.py") $Ext
if ($LASTEXITCODE -ne 0) { throw "the extension did not pass check_mcpb.py" }

Write-Host "== check: the floating capsule draws on this screen"
# Informational here (a build machine may have no desktop session); the
# workflow runs the same check as a required step.
& (Join-Path $Ext "runtime\brain\python\python.exe") -I -B (Join-Path $Ext "runtime\overlay\freefall_overlay_win.py") selfcheck
if ($LASTEXITCODE -ne 0) { Write-Warning "the capsule did not draw here (exit $LASTEXITCODE)" }
Get-ChildItem -LiteralPath $Ext -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force

Write-Host "== mcpb pack ($McpbVersion)"
$Bundle = Join-Path $Out "freefall-claude-$Version.mcpb"
if (Test-Path -LiteralPath $Bundle) { Remove-Item -LiteralPath $Bundle -Force }
npx --yes "@anthropic-ai/mcpb@$McpbVersion" pack $Ext $Bundle
if ($LASTEXITCODE -ne 0) { throw "mcpb pack failed" }
$Size = [math]::Round((Get-Item -LiteralPath $Bundle).Length / 1MB, 1)
$Hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $Bundle).Hash
Write-Host "built $Bundle ($Size MB, SHA-256 $Hash)"
