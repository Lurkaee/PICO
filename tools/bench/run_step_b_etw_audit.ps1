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
$summaryPath = Join-Path $runAuditDir "pico_step_b_summary.txt"
$outJson = Join-Path $OutputDir "voice_bench_results.json"
$outMd = Join-Path $OutputDir "voice_bench_results.md"
$traceName = "pico_step_b_etw"
$traceStarted = $false

function Get-UniqueSummaryCounter {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Text,
        [Parameter(Mandatory = $true)]
        [string]$LabelPattern,
        [Parameter(Mandatory = $true)]
        [string]$Label,
        [Parameter(Mandatory = $false)]
        [bool]$Required = $true
    )
    $labelRegex = [regex]::new($LabelPattern, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
    $labelledMatches = @()
    foreach ($rawLine in ($Text -split "\r?\n")) {
        $line = $rawLine.TrimEnd("`r")
        $m = $labelRegex.Match($line)
        if ($m.Success) {
            $labelledMatches += $m
        }
    }
    if ($labelledMatches.Count -eq 0) {
        if ($Required) {
            throw "Trace integrity validation failed: missing '$Label' counter in tracerpt summary."
        }
        return $null
    }
    if ($labelledMatches.Count -gt 1) {
        throw "Trace integrity validation failed: ambiguous duplicate '$Label' counters ($($labelledMatches.Count)) in tracerpt summary."
    }
    $rawVal = $labelledMatches[0].Groups[1].Value.Trim()
    [int64]$parsed = 0
    if ($rawVal -notmatch '^\d+$' -or -not [int64]::TryParse($rawVal, [ref]$parsed) -or $parsed -lt 0) {
        throw "Trace integrity validation failed: malformed '$Label' value '$rawVal' in tracerpt summary."
    }
    return $parsed
}

function Get-EventTraceHeaderNode {
    param(
        [Parameter(Mandatory = $true)]
        [xml]$XmlDoc
    )
    $nsMgr = New-Object System.Xml.XmlNamespaceManager($XmlDoc.NameTable)
    $nsMgr.AddNamespace("e", "http://schemas.microsoft.com/win/2004/08/events/event")
    $nsMgr.AddNamespace("t", "http://schemas.microsoft.com/win/2004/08/events/trace")
    $headerEvents = $XmlDoc.SelectNodes("//e:Event[e:RenderingInfo/e:Opcode='Header' and e:RenderingInfo/t:EventName='EventTrace']", $nsMgr)
    if ($null -eq $headerEvents -or $headerEvents.Count -eq 0) {
        throw "Trace integrity validation failed: missing EventTrace Header event in XML export."
    }
    if ($headerEvents.Count -ne 1) {
        throw "Trace integrity validation failed: ambiguous duplicate EventTrace Header events ($($headerEvents.Count)) in XML export."
    }
    return $headerEvents[0]
}

function Get-UniqueXmlHeaderCounter {
    param(
        [Parameter(Mandatory = $true)]
        [System.Xml.XmlElement]$HeaderEvent,
        [Parameter(Mandatory = $true)]
        [System.Xml.XmlNamespaceManager]$NsMgr,
        [Parameter(Mandatory = $true)]
        [string]$DataName
    )
    $nodes = $HeaderEvent.SelectNodes("e:EventData/e:Data[@Name='$DataName']", $NsMgr)
    if ($null -eq $nodes -or $nodes.Count -eq 0) {
        throw "Trace integrity validation failed: missing ETL header '$DataName' counter in EventTrace Header."
    }
    if ($nodes.Count -ne 1) {
        throw "Trace integrity validation failed: ambiguous duplicate ETL header '$DataName' nodes ($($nodes.Count)) in EventTrace Header."
    }
    $rawVal = ($nodes[0].InnerText + "").Trim()
    [int64]$parsed = 0
    if (-not [int64]::TryParse($rawVal, [ref]$parsed) -or $parsed -lt 0) {
        throw "Trace integrity validation failed: malformed ETL header '$DataName' value '$rawVal' in EventTrace Header."
    }
    return $parsed
}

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

    & tracerpt $etlPath -o $xmlPath -of XML -summary $summaryPath
    if ($LASTEXITCODE -ne 0) {
        throw "tracerpt XML/summary export failed with exit code $LASTEXITCODE"
    }

    if (-not (Test-Path -LiteralPath $summaryPath)) {
        throw "Trace integrity validation failed: summary file not found at '$summaryPath'."
    }
    if (-not (Test-Path -LiteralPath $xmlPath)) {
        throw "Trace integrity validation failed: XML export not found at '$xmlPath'."
    }

    $summaryText = Get-Content -LiteralPath $summaryPath -Raw -Encoding UTF8
    if ([string]::IsNullOrWhiteSpace($summaryText)) {
        throw "Trace integrity validation failed: summary file '$summaryPath' is empty."
    }

    $summaryEventsLost = Get-UniqueSummaryCounter `
        -Text $summaryText `
        -LabelPattern '^[ \t]*(?:Total[ \t]+)?Events[ \t]+Lost(?:(?=[ \t:=]|$)(?:[ \t]*[:=])?[ \t]*(.*))$' `
        -Label "Events Lost" `
        -Required $true

    $summaryBuffersLost = Get-UniqueSummaryCounter `
        -Text $summaryText `
        -LabelPattern '^[ \t]*(?:Total[ \t]+)?Buffers[ \t]+Lost(?:(?=[ \t:=]|$)(?:[ \t]*[:=])?[ \t]*(.*))$' `
        -Label "Buffers Lost" `
        -Required $false

    try {
        [xml]$xmlDoc = Get-Content -LiteralPath $xmlPath -Raw -Encoding UTF8
    } catch {
        throw "Trace integrity validation failed: malformed XML export '$xmlPath': $($_.Exception.Message)"
    }

    $headerEvent = Get-EventTraceHeaderNode -XmlDoc $xmlDoc
    $xmlNsMgr = New-Object System.Xml.XmlNamespaceManager($xmlDoc.NameTable)
    $xmlNsMgr.AddNamespace("e", "http://schemas.microsoft.com/win/2004/08/events/event")
    $xmlEventsLost = Get-UniqueXmlHeaderCounter -HeaderEvent $headerEvent -NsMgr $xmlNsMgr -DataName "EventsLost"
    $xmlBuffersLost = Get-UniqueXmlHeaderCounter -HeaderEvent $headerEvent -NsMgr $xmlNsMgr -DataName "BuffersLost"

    if ($summaryEventsLost -ne $xmlEventsLost) {
        throw "Trace integrity validation failed: summary Events Lost ($summaryEventsLost) disagrees with XML EventsLost ($xmlEventsLost)."
    }
    if ($null -ne $summaryBuffersLost -and $summaryBuffersLost -ne $xmlBuffersLost) {
        throw "Trace integrity validation failed: summary Buffers Lost ($summaryBuffersLost) disagrees with XML BuffersLost ($xmlBuffersLost)."
    }
    if ($xmlEventsLost -ne 0 -or $xmlBuffersLost -ne 0) {
        throw "Trace integrity validation failed: ETW trace is incomplete (EventsLost=$xmlEventsLost, BuffersLost=$xmlBuffersLost; both must be 0)."
    }

    Write-Output "EVENTS_LOST: $xmlEventsLost"
    Write-Output "BUFFERS_LOST: $xmlBuffersLost"
    Write-Output "SUMMARY_PATH: $summaryPath"
    Write-Output "AUDIT_COMPLETE: $runAuditDir"
    Write-Output "ETL_PATH: $etlPath"
    Write-Output "XML_PATH: $xmlPath"
} catch {
    $primaryMessage = $_.Exception.Message
    if ($traceStarted) {
        & logman stop $traceName -ets | Out-Null
        $cleanupExitCode = $LASTEXITCODE
        $traceStarted = $false
        if ($cleanupExitCode -ne 0) {
            throw "$primaryMessage | ETW cleanup failed: logman stop $traceName -ets exited with code $cleanupExitCode. Attempt manual recovery with: logman stop $traceName -ets"
        }
    }
    throw
} finally {
    if ($traceStarted) {
        & logman stop $traceName -ets | Out-Null
        $cleanupExitCode = $LASTEXITCODE
        if ($cleanupExitCode -ne 0) {
            Write-Error "ETW cleanup failed: logman stop $traceName -ets exited with code $cleanupExitCode. Attempt manual recovery with: logman stop $traceName -ets" -ErrorAction Continue
        }
    }
}
