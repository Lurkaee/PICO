<#
.SYNOPSIS
Runs the P11.3 Step B Option B benchmark inside an atomic Administrator ETW trace.

.DESCRIPTION
Creates a fresh, uniquely identified run directory under C:\Temp\pico-step-b-audit
so stale ETL/XML artifacts cannot be mistaken for current evidence. Stops any
active ETW session safely on failure and aborts before XML export if provider
setup, benchmark execution, or trace shutdown fails.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ManifestPath,

    [Parameter(Mandatory = $true)]
    [string]$OptionBCorpusDir,

    [Parameter(Mandatory = $true)]
    [string]$OutputDir,

    [Parameter(Mandatory = $false)]
    [string]$AuditRoot = "C:\Temp\pico-step-b-audit",

    [Parameter(Mandatory = $false)]
    [string]$PythonExe = "python"
)

$ErrorActionPreference = "Stop"

$runStamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ") + "_" + ([guid]::NewGuid().ToString("N").Substring(0, 8))
$runAuditDir = Join-Path $AuditRoot ("run_" + $runStamp)
New-Item -ItemType Directory -Path $runAuditDir -Force | Out-Null
New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null

$etlPath = Join-Path $runAuditDir "pico_step_b.etl"
$xmlPath = Join-Path $runAuditDir "pico_step_b_events.xml"
$outJson = Join-Path $OutputDir "voice_bench_results.json"
$outMd = Join-Path $OutputDir "voice_bench_results.md"
$traceName = "pico_step_b_etw"
$traceStarted = $false

try {
    & logman create trace $traceName -ow -o $etlPath -p "Microsoft-Windows-Kernel-File" 0x1290 -nb 16 16 -bs 1024 -ets
    if ($LASTEXITCODE -ne 0) {
        throw "logman create trace failed with exit code $LASTEXITCODE"
    }
    $traceStarted = $true

    & logman update trace $traceName -p "Microsoft-Windows-DNS-Client" 0xffffffffffffffff -ets
    if ($LASTEXITCODE -ne 0) {
        throw "logman update Microsoft-Windows-DNS-Client failed with exit code $LASTEXITCODE"
    }

    & logman update trace $traceName -p "Microsoft-Windows-TCPIP" 0xffffffffffffffff -ets
    if ($LASTEXITCODE -ne 0) {
        throw "logman update Microsoft-Windows-TCPIP failed with exit code $LASTEXITCODE"
    }

    & $PythonExe tools/bench/voice_bench.py `
        --manifest-path $ManifestPath `
        --option-b-corpus-dir $OptionBCorpusDir `
        --output-json $outJson `
        --output-md $outMd
    if ($LASTEXITCODE -ne 0) {
        throw "voice_bench.py failed with exit code $LASTEXITCODE"
    }

    & logman stop $traceName -ets
    if ($LASTEXITCODE -ne 0) {
        throw "logman stop failed with exit code $LASTEXITCODE (run 'logman stop $traceName -ets' manually if still active)"
    }
    $traceStarted = $false

    & tracerpt $etlPath -o $xmlPath -of XML
    if ($LASTEXITCODE -ne 0) {
        throw "tracerpt XML export failed with exit code $LASTEXITCODE"
    }

    Write-Output "AUDIT_COMPLETE: $runAuditDir"
    Write-Output "ETL_PATH: $etlPath"
    Write-Output "XML_PATH: $xmlPath"
} finally {
    if ($traceStarted) {
        & logman stop $traceName -ets | Out-Null
    }
}
