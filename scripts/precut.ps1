param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PreCutArgs
)
$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$oldPythonPath = $env:PYTHONPATH
if ($oldPythonPath) { $env:PYTHONPATH = "$root;$oldPythonPath" } else { $env:PYTHONPATH = $root }

# Prefer an explicit runtime, then the DSH bundled Python on this machine,
# then a normal Python on PATH. This keeps the launcher usable in both
# desktop-agent and standalone environments.
$python = $env:PRECUT_PYTHON
if (-not $python) {
    $dshPython = Join-Path $env:USERPROFILE ".dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
    if (Test-Path $dshPython) { $python = $dshPython }
}
if (-not $python) {
    $command = Get-Command python -ErrorAction SilentlyContinue
    if ($command) { $python = $command.Source }
}
if (-not $python) {
    $command = Get-Command py -ErrorAction SilentlyContinue
    if ($command) { $python = $command.Source }
}
if (-not $python) { throw "Python not found. Set PRECUT_PYTHON to a Python 3.10+ executable." }

if (-not $env:PRECUT_FFMPEG) {
    $command = Get-Command ffmpeg -ErrorAction SilentlyContinue
    if ($command) { $env:PRECUT_FFMPEG = $command.Source }
}
if (-not $env:PRECUT_FFPROBE) {
    $command = Get-Command ffprobe -ErrorAction SilentlyContinue
    if ($command) { $env:PRECUT_FFPROBE = $command.Source }
}
if (-not $env:PRECUT_FFMPEG) {
    $neighborFfmpeg = Join-Path $root "..\cutready\bin\ffmpeg.exe"
    if (Test-Path $neighborFfmpeg) { $env:PRECUT_FFMPEG = (Resolve-Path $neighborFfmpeg).Path }
}
if (-not $env:PRECUT_FFPROBE) {
    $neighborFfprobe = Join-Path $root "..\cutready\bin\ffprobe.exe"
    if (Test-Path $neighborFfprobe) { $env:PRECUT_FFPROBE = (Resolve-Path $neighborFfprobe).Path }
}

& $python -m precut @PreCutArgs
exit $LASTEXITCODE
