# TUX Cloud CLI 설치 (Windows PowerShell). 사용법:
#   irm __TUXPVC_URL__/install-windows | iex
# 다시 실행하면 최신 버전으로 바뀐다. 설치 위치: %LOCALAPPDATA%\tuxpvc
$ErrorActionPreference = "Stop"
$Base = if ($env:TUXPVC_URL) { $env:TUXPVC_URL } else { "__TUXPVC_URL__" }
$App = Join-Path $env:LOCALAPPDATA "tuxpvc"

# Python 3.10 이상을 찾는다. py 런처가 있으면 그것으로 실제 경로를 얻는다 (Microsoft Store 가짜 python 피하기)
$Py = $null
foreach ($candidate in @("py -3", "python", "python3")) {
    $parts = $candidate -split " "
    $exe = $parts[0]
    $pre = @($parts | Select-Object -Skip 1)
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
    try {
        $out = & $exe @pre -c "import sys; print(sys.executable if sys.version_info >= (3, 10) else '')" 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) { $Py = "$out".Trim(); break }
    } catch { }
}
if (-not $Py) {
    Write-Host "Python 3.10 이상이 필요합니다. 'winget install Python.Python.3.12' 로 설치한 뒤 PowerShell을 다시 열고 실행하세요."
    return
}
if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
    Write-Host "참고: ssh 프로그램이 없습니다. 설정 > 선택적 기능에서 'OpenSSH 클라이언트'를 설치하세요."
}

New-Item -ItemType Directory -Force -Path $App | Out-Null
$tmp = Join-Path $App "tuxpvc.py.new"
Invoke-WebRequest -UseBasicParsing -Uri "$Base/client" -OutFile $tmp
& $Py -c "import ast, sys; ast.parse(open(sys.argv[1], encoding='utf-8').read())" $tmp
if ($LASTEXITCODE -ne 0) { Write-Host "받은 파일이 올바르지 않습니다. 다시 실행하세요."; return }
Move-Item -Force $tmp (Join-Path $App "tuxpvc.py")

# 실행 명령 tuxpvc.cmd. 설치할 때 찾은 Python으로 실행한다
$cmdText = "@echo off`r`nif not defined TUXPVC_URL set ""TUXPVC_URL=$Base""`r`n""$Py"" ""%~dp0tuxpvc.py"" %*`r`n"
[System.IO.File]::WriteAllText((Join-Path $App "tuxpvc.cmd"), $cmdText, (New-Object System.Text.UTF8Encoding $false))

# 사용자 PATH에 설치 폴더를 더한다 (한 번만)
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not (($userPath -split ";") -contains $App)) {
    [Environment]::SetEnvironmentVariable("Path", (($userPath.TrimEnd(";") + ";" + $App).TrimStart(";")), "User")
    $env:Path = "$env:Path;$App"
}
Write-Host "설치했습니다: $App\tuxpvc.cmd"
Write-Host "PowerShell을 다시 연 뒤 tuxpvc 를 실행하세요."
