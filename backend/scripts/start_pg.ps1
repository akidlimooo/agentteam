# 启动本地测试用 PostgreSQL（pg_ctl 守护进程，不随终端退出）
$ErrorActionPreference = "Stop"
$pgHome = "$env:USERPROFILE\.local\tools\pgsql16"
$data = "$env:LOCALAPPDATA\Temp\dbops-pgdata"
$port = 55432

function Test-Port {
    param($p)
    try {
        $c = New-Object System.Net.Sockets.TcpClient
        $c.Connect("127.0.0.1", $p)
        $c.Close()
        return $true
    } catch { return $false }
}

if (Test-Port $port) {
    Write-Output "PostgreSQL already running on $port"
    exit 0
}

if (Test-Path "$data\postmaster.pid") {
    Remove-Item "$data\postmaster.pid" -Force -ErrorAction SilentlyContinue
}

if (-not (Test-Path "$data\PG_VERSION")) {
    & "$pgHome\bin\initdb.exe" -D $data -U postgres -E UTF8 --auth=trust --locale=C | Out-Null
}

Start-Process -FilePath "$pgHome\bin\pg_ctl.exe" `
    -ArgumentList @("start", "-D", $data, "-o", "-p $port -c listen_addresses=127.0.0.1") `
    -WindowStyle Hidden

for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Milliseconds 500
    if (Test-Port $port) {
        Write-Output "PostgreSQL started on $port"
        exit 0
    }
}
Write-Error "PostgreSQL failed to start"
exit 1
