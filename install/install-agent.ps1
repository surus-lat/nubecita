# Instalador de nubecita-agent para Windows (PowerShell 5.1+ / 7+)
# Uso:
#   powershell -ExecutionPolicy Bypass -File install-agent.ps1 -Server https://tu-nubecita -Token TOKEN [-NodeClass dedicated|shared]
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [string]$Token = "",
    [ValidateSet("dedicated", "shared")][string]$NodeClass = "dedicated",
    [string]$Schedule = "",
    [int]$IdleSeconds = 0,
    [string]$Runtime = "auto",
    [switch]$NoService
)

$ErrorActionPreference = "Stop"
$Server = $Server.TrimEnd("/")

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { $py = Get-Command py -ErrorAction SilentlyContinue }
if (-not $py) {
    Write-Error "Se requiere Python 3.10+ en PATH (podés instalarlo con: winget install Python.Python.3.12)"
}

$InstallDir = Join-Path $env:LOCALAPPDATA "nubecita-agent"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

$AgentPy = Join-Path $InstallDir "nubecita_agent.py"
Write-Host "[1/4] Descargando nubecita_agent.py desde $Server..."
Invoke-WebRequest -UseBasicParsing -Uri "$Server/agent/nubecita_agent.py" -OutFile $AgentPy

$CmdWrapper = Join-Path $InstallDir "nubecita-agent.cmd"
@"
@echo off
"$($py.Source)" "$AgentPy" %*
"@ | Set-Content -Path $CmdWrapper -Encoding ASCII

Write-Host "[2/4] Ejecutando preflight..."
& $py.Source $AgentPy preflight

if ($Token -ne "") {
    Write-Host "[3/4] Enrolando máquina ($NodeClass) en $Server..."
    $argsList = @($AgentPy, "enroll", "--server", $Server, "--token", $Token, "--class", $NodeClass, "--runtime", $Runtime)
    if ($Schedule -ne "") { $argsList += @("--schedule", $Schedule) }
    if ($IdleSeconds -gt 0) { $argsList += @("--idle-seconds", "$IdleSeconds") }
    & $py.Source @argsList

    if (-not $NoService) {
        Write-Host "[4/4] Registrando tarea programada NubecitaAgent..."
        $action = New-ScheduledTaskAction -Execute $py.Source -Argument "`"$AgentPy`" run"
        $trigger = New-ScheduledTaskTrigger -AtLogOn
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
        Register-ScheduledTask -TaskName "NubecitaAgent" -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
        Start-ScheduledTask -TaskName "NubecitaAgent" -ErrorAction SilentlyContinue
    }
}

Write-Host "Listo. Wrapper instalado en $CmdWrapper"
