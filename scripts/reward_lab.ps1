param(
    [ValidateSet('serve', 'run', 'test', 'verify', 'view')]
    [string] $Action = 'serve',
    [ValidateRange(0,65535)] [int] $Port = 8765,
    [switch] $Complete,
    [switch] $OpenBrowser,
    [string] $ReportDirectory,
    [switch] $Functional,
    [string] $Report
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$work = Join-Path $project 'artifacts/route-b-20261222'
$python = Join-Path $work 'labenv/Scripts/python.exe'
if (!(Test-Path -LiteralPath $python)) {
    throw 'Local lab interpreter missing. See docs/REWARD_LAB.md for portable setup.'
}
$cmd = if ($Action -eq 'view') { 'serve' } else { $Action }
$arguments = @('-B', '-X', 'utf8', '-m', 'gametrace.lab', $cmd, '--workspace', $work, '--port', $Port)
if ($Action -in @('serve', 'run', 'test')) {
    $binary = Join-Path $work 'mysql84/mysql-8.4.13.1-winx64/bin/mysqld.exe'
    if (!(Test-Path -LiteralPath $binary)) { throw 'Local MySQL binary missing.' }
    $arguments += @('--mysqld', $binary)
}
if (!$ReportDirectory) { $ReportDirectory = Join-Path $project 'artifacts/self-test-20261222/reports' }
$arguments += @('--reports', $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ReportDirectory))
if ($Complete) { $arguments += '--complete' }
if ($OpenBrowser) { $arguments += '--open-browser' }
if ($Functional) { $arguments += '--functional' }
if ($Report) { $arguments += @('--report', (Resolve-Path -LiteralPath $Report).Path) }
$keys = @('TEMP', 'TMP', 'TMPDIR', 'PYTHONPATH')
$old = @{}
foreach ($key in $keys) { $old[$key] = [Environment]::GetEnvironmentVariable($key) }
Push-Location -LiteralPath $work
try {
    $env:TEMP = Join-Path $work 'tmp'
    $env:TMP = $env:TEMP
    $env:TMPDIR = $env:TEMP
    $env:PYTHONPATH = "$(Join-Path $project 'src');$project"
    & $python @arguments
    if ($LASTEXITCODE -ne 0) { throw "GameTrace exited with status $LASTEXITCODE" }
} finally {
    Pop-Location
    foreach ($key in $keys) { [Environment]::SetEnvironmentVariable($key, $old[$key]) }
}
