[CmdletBinding()]
param(
    [ValidateRange(1, 65535)][int]$Port = 8765,
    [string]$Serial,
    [string]$DebugApk,
    [string]$Directory = (Join-Path ([Environment]::GetFolderPath('UserProfile')) 'MirrorChecker')
)
$ErrorActionPreference = 'Stop'
$priorPath = $env:PYTHONPATH
$forwarded = $false
try {
    $env:PYTHONPATH = Join-Path $PSScriptRoot 'python'
    python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
    if ($LASTEXITCODE) { throw '需要 Python 3.11 或更高版本' }
    git -C $PSScriptRoot rev-parse --verify HEAD | Out-Null
    if ($LASTEXITCODE) { throw '请从 Git 检出目录启动，用于记录计算版本' }
    if ($DebugApk -and !$Serial) { throw '安装开发 APK 需要指定 -Serial' }
    if ($Serial) {
        $state = adb -s $Serial get-state
        if ($LASTEXITCODE -or $state -ne 'device') { throw '设备未授权或未连接' }
        if ($DebugApk) {
            adb -s $Serial install -r (Resolve-Path -LiteralPath $DebugApk).Path
            if ($LASTEXITCODE) { throw '安装开发 APK 失败' }
        }
        adb -s $Serial reverse --no-rebind "tcp:$Port" "tcp:$Port"
        if ($LASTEXITCODE) { throw 'USB 反向端口设置失败，请检查端口占用' }
        $forwarded = $true
    }
    python -m mirror_cli workbench --port $Port --directory $Directory
    if ($LASTEXITCODE) { throw '工作台启动或运行失败' }
} finally {
    $env:PYTHONPATH = $priorPath
    if ($forwarded) { adb -s $Serial reverse --remove "tcp:$Port" }
}
