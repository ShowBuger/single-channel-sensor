param([string]$OutputPath)
$ErrorActionPreference = 'Stop'
$taskRoot = Split-Path -Parent $PSScriptRoot
$taskInstall = -not $OutputPath
if ($taskInstall) { $OutputPath = Join-Path $taskRoot 'FIELD.pending.exe' }
$taskCompiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
if (-not (Test-Path -LiteralPath $taskCompiler)) { $taskCompiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework/v4.0.30319/csc.exe' }
if (-not (Test-Path -LiteralPath $taskCompiler)) { throw 'Windows .NET Framework C# compiler not found.' }
& $taskCompiler /nologo /target:exe /optimize+ /reference:System.Web.Extensions.dll ("/out:" + $OutputPath) (Join-Path $PSScriptRoot 'Server.cs')
if ($LASTEXITCODE -ne 0) { throw 'FIELD build failed.' }
Write-Output "Built $OutputPath"
if ($taskInstall) {
    # 旧程序运行时保留已编译的新版本，启动脚本会优先使用它。
    try { Copy-Item -LiteralPath $OutputPath -Destination (Join-Path $taskRoot 'FIELD.exe') -Force -ErrorAction Stop }
    catch [System.IO.IOException] { Write-Output 'FIELD.exe is running; launch the new build with Start FIELD.cmd.' }
}
