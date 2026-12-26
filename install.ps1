param(
    [string]$TargetRoot = (Join-Path $env:USERPROFILE ".gemini\config\skills"),
    [switch]$IncludeSuite,
    [switch]$RunTests
)

$ErrorActionPreference = "Stop"
$SourceSkills = Join-Path $PSScriptRoot "skills"
if (-not (Test-Path (Join-Path $SourceSkills "agy-cx-delegate\SKILL.md"))) {
    throw "Cannot find skills\agy-cx-delegate\SKILL.md next to install.ps1. Extract the full archive first."
}

$SkillNames = @("agy-cx-delegate")
if ($IncludeSuite) {
    $SkillNames += @("autonomous-loop", "blast-radius", "create-verification-skill", "perf-experiment")
}

Write-Host "[1/3] Installing $($SkillNames -join ', ') -> $TargetRoot (existing .state/ preserved)..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $TargetRoot | Out-Null

foreach ($skill in $SkillNames) {
    $srcDir = Join-Path $SourceSkills $skill
    $dstDir = Join-Path $TargetRoot $skill
    New-Item -ItemType Directory -Force -Path $dstDir | Out-Null
    Get-ChildItem -Path $srcDir -Recurse -File | ForEach-Object {
        $rel = $_.FullName.Substring($srcDir.Length).TrimStart('\', '/')
        $dstPath = Join-Path $dstDir $rel
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dstPath) | Out-Null
        Copy-Item -Path $_.FullName -Destination $dstPath -Force
    }
}

$Python = Get-Command python -ErrorAction SilentlyContinue
if (-not $Python) {
    Write-Warning "Python not found in PATH. Files were copied, but verification was skipped."
    exit 0
}

$WorkerDir = Join-Path $TargetRoot "agy-cx-delegate"
Write-Host "[2/3] Checking Python syntax..." -ForegroundColor Cyan
& python -m py_compile `
    (Join-Path $WorkerDir "scripts\codex_worker.py") `
    (Join-Path $WorkerDir "scripts\codex_queue_watch.py") `
    (Join-Path $PSScriptRoot "tools\skill_audit.py")
if ($LASTEXITCODE -ne 0) { throw "py_compile failed." }

Write-Host "[3/3] Probing local Codex CLI..." -ForegroundColor Cyan
& python (Join-Path $WorkerDir "scripts\codex_worker.py") probe
if ($LASTEXITCODE -ne 0) {
    Write-Warning "codex.exe not auto-detected yet. Install/sign in to OpenAI Codex Desktop or set CODEX_EXE."
}

if ($RunTests) {
    Write-Host "[Extra] Running full offline unittest suite..." -ForegroundColor Cyan
    & python -m unittest discover -s (Join-Path $WorkerDir "tests") -p "test_*.py" -v
    if ($LASTEXITCODE -ne 0) { throw "Regression tests failed." }
}

Write-Host "Done! Installed to $TargetRoot" -ForegroundColor Green
