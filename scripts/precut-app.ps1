param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PreCutAppArgs
)
$launcher = Join-Path $PSScriptRoot "precut.ps1"
& $launcher app --open @PreCutAppArgs
exit $LASTEXITCODE

