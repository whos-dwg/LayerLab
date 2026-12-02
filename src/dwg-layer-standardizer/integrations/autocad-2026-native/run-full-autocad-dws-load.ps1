param(
    [Parameter(Mandatory = $true)]
    [string]$Drawing,

    [Parameter(Mandatory = $true)]
    [string]$CommandFile,

    [Parameter(Mandatory = $true)]
    [string]$Marker,

    [string]$AutoCadExe = '',

    [int]$TimeoutSeconds = 600
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'native-common.ps1')

$autoCadProgId = $env:LAYERLAB_AUTOCAD_PROGID
if ([string]::IsNullOrWhiteSpace($autoCadProgId)) { $autoCadProgId = 'AutoCAD.Application.25.1' }
$autoCadProgId = $autoCadProgId.Trim()
$expectedVersion = '25.1'
if ($autoCadProgId -match '\.([0-9]+\.[0-9]+)$') { $expectedVersion = $Matches[1] }

$drawingPath = (Resolve-Path -LiteralPath $Drawing).Path
$commandPath = (Resolve-Path -LiteralPath $CommandFile).Path
$markerPath = [System.IO.Path]::GetFullPath($Marker)
$commandText = [System.IO.File]::ReadAllText($commandPath).Trim()
if (-not $commandText) { throw 'The AutoCAD DWS load command is empty.' }

$acadPath = if (-not [string]::IsNullOrWhiteSpace($AutoCadExe)) {
    $AutoCadExe.Trim()
} else {
    Join-Path (Get-LayerLabAutoCadRoot) 'acad.exe'
}

$script:AutoCadTransientRpcErrors = @(
    -2147418111, # 0x80010001 RPC_E_CALL_REJECTED
    -2147417846  # 0x8001010A RPC_E_SERVERCALL_RETRYLATER
)

function Invoke-AutoCadCom(
    [Parameter(Mandatory = $true)]
    [scriptblock]$Operation,

    [Parameter(Mandatory = $true)]
    [string]$Description,

    [int]$Attempts = 80,
    [int]$DelayMilliseconds = 250
) {
    for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
        try {
            return & $Operation
        }
        catch [System.Runtime.InteropServices.COMException] {
            if ($_.Exception.HResult -notin $script:AutoCadTransientRpcErrors) { throw }
            if ($attempt -eq $Attempts) {
                throw "AutoCAD remained busy while $Description after $Attempts attempts: $($_.Exception.Message)"
            }
            Start-Sleep -Milliseconds $DelayMilliseconds
        }
    }
}

function Invoke-StandaloneAutoCadDwsLoad(
    [Parameter(Mandatory = $true)]
    [string]$ExecutablePath,

    [Parameter(Mandatory = $true)]
    [string]$DrawingPath,

    [Parameter(Mandatory = $true)]
    [string]$CommandText,

    [Parameter(Mandatory = $true)]
    [string]$MarkerPath,

    [string]$FallbackReason,

    [int]$TimeoutSeconds
) {
    if (-not (Test-Path -LiteralPath $ExecutablePath)) {
        throw "Could not attach to a running AutoCAD desktop session ($FallbackReason) and standalone AutoCAD executable was not found: $ExecutablePath"
    }
    $scriptDirectory = Split-Path -Parent $commandPath
    $batchScript = Join-Path $scriptDirectory ('standalone-dws-load.' + [Guid]::NewGuid().ToString('N').Substring(0, 8) + '.scr')
    $quitCommand = '(if (> (getvar "DBMOD") 0) (command "_.QUIT" "_N") (command "_.QUIT"))'
    [System.IO.File]::WriteAllLines($batchScript, @($CommandText, $quitCommand), [System.Text.UTF8Encoding]::new($false))

    $process = $null
    try {
        $arguments = @('"' + $DrawingPath + '"', '/nologo', '/b', ('"' + $batchScript + '"'))
        $process = Start-Process -FilePath $ExecutablePath -ArgumentList $arguments `
            -WindowStyle Minimized -WorkingDirectory (Split-Path -Parent $DrawingPath) -PassThru
        $null = $process.Handle

        $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
        while ([DateTime]::UtcNow -lt $deadline -and -not (Test-Path -LiteralPath $MarkerPath)) {
            if ($process.HasExited) { break }
            Start-Sleep -Milliseconds 250
        }
        if (-not (Test-Path -LiteralPath $MarkerPath)) {
            if ($process.HasExited) {
                throw "Background AutoCAD 2026 exited (code $($process.ExitCode)) before completing DWS load validation."
            }
            throw "Background AutoCAD 2026 timed out after $TimeoutSeconds seconds before reporting a successful DWS load."
        }
        $markerValue = [System.IO.File]::ReadAllText($MarkerPath).Trim()
        if ($markerValue -ne 'LAYERLAB_DWS_LOAD_PASS') {
            throw "Background AutoCAD reported an invalid DWS load marker: $markerValue"
        }
        [void]$process.WaitForExit(30000)

        [PSCustomObject]@{
            Status = 'PASS'
            ExecutionMode = 'standalone_background'
            FallbackReason = $FallbackReason
            AutoCadExecutable = $ExecutablePath
            ValidationCopy = $DrawingPath
            ActualDwsLoad = $true
        } | ConvertTo-Json -Compress
    }
    finally {
        if ($null -ne $process) {
            try {
                if (-not $process.HasExited) {
                    try { $process.Kill() }
                    catch [System.InvalidOperationException] { }
                    [void]$process.WaitForExit(5000)
                }
            }
            finally {
                $process.Dispose()
            }
        }
        Remove-Item -LiteralPath $batchScript -Force -ErrorAction SilentlyContinue
    }
}

$application = $null
$documents = $null
$originalDocument = $null
$validationDocument = $null
$originalPath = $null
$autoCadVersion = $null
$fallbackReason = $null
$attachedReady = $false

try {
    try {
        $application = Invoke-AutoCadCom -Description "connecting to the AutoCAD desktop session ($autoCadProgId)" -Operation {
            [Runtime.InteropServices.Marshal]::GetActiveObject($autoCadProgId)
        }
        $autoCadVersion = [string](Invoke-AutoCadCom -Description 'reading the AutoCAD version' -Operation {
            $application.Version
        })
        if ($autoCadVersion -notmatch ('^' + [regex]::Escape($expectedVersion) + '(?![0-9])')) {
            throw "Expected AutoCAD $expectedVersion for $autoCadProgId, received $autoCadVersion."
        }
        $documents = Invoke-AutoCadCom -Description 'accessing the AutoCAD document collection' -Operation {
            # A COM Documents collection is enumerable. Keep it as one automation
            # object instead of allowing PowerShell to unwrap it into Document items.
            Write-Output -NoEnumerate $application.Documents
        }
        $documentCount = [int](Invoke-AutoCadCom -Description 'counting open AutoCAD documents' -Operation {
            $documents.Count
        })
        if ($documentCount -gt 0) {
            $originalDocument = Invoke-AutoCadCom -Description 'reading the active AutoCAD document' -Operation {
                $application.ActiveDocument
            }
            $originalPath = [string](Invoke-AutoCadCom -Description 'reading the active document path' -Operation {
                $originalDocument.FullName
            })
            $activeCommands = [string](Invoke-AutoCadCom -Description 'checking whether AutoCAD is idle' -Operation {
                $originalDocument.GetVariable('CMDNAMES')
            })
            if (-not [string]::IsNullOrWhiteSpace($activeCommands)) {
                throw "AutoCAD is busy with an active command: $activeCommands"
            }
        }
        for ($index = 0; $index -lt $documentCount; $index++) {
            $openDocument = Invoke-AutoCadCom -Description "reading open AutoCAD document $index" -Operation {
                $documents.Item($index)
            }
            try {
                $openPath = [string](Invoke-AutoCadCom -Description "reading open AutoCAD document $index path" -Operation {
                    $openDocument.FullName
                })
                if ([string]::Equals($openPath, $drawingPath,
                        [StringComparison]::OrdinalIgnoreCase)) {
                    throw 'The disposable DWS validation copy is already open in AutoCAD.'
                }
            }
            finally {
                [Runtime.InteropServices.Marshal]::ReleaseComObject($openDocument) | Out-Null
            }
        }
        $attachedReady = $true
    }
    catch {
        $fallbackReason = $_.Exception.Message
        if ($null -ne $originalDocument) {
            try { [Runtime.InteropServices.Marshal]::ReleaseComObject($originalDocument) | Out-Null } catch { }
            $originalDocument = $null
        }
        if ($null -ne $documents) {
            try { [Runtime.InteropServices.Marshal]::ReleaseComObject($documents) | Out-Null } catch { }
            $documents = $null
        }
        if ($null -ne $application) {
            try { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($application) | Out-Null } catch { }
            $application = $null
        }
    }

    if (-not $attachedReady) {
        Invoke-StandaloneAutoCadDwsLoad `
            -ExecutablePath $acadPath `
            -DrawingPath $drawingPath `
            -CommandText $commandText `
            -MarkerPath $markerPath `
            -FallbackReason $fallbackReason `
            -TimeoutSeconds $TimeoutSeconds
        return
    }

    $validationDocument = Invoke-AutoCadCom -Description 'opening the disposable DWS validation drawing' -Operation {
        $documents.Open($drawingPath, $false)
    }
    Invoke-AutoCadCom -Description 'activating the disposable DWS validation drawing' -Operation {
        $validationDocument.Activate()
    }
    Invoke-AutoCadCom -Description 'sending the DWS load command to AutoCAD' -Operation {
        $validationDocument.SendCommand($commandText + "`r")
    }

    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    while ([DateTime]::UtcNow -lt $deadline -and -not (Test-Path -LiteralPath $markerPath)) {
        Start-Sleep -Milliseconds 250
    }
    if (-not (Test-Path -LiteralPath $markerPath)) {
        throw 'AutoCAD did not report a successful DWS load before the timeout.'
    }
    $markerValue = [System.IO.File]::ReadAllText($markerPath).Trim()
    if ($markerValue -ne 'LAYERLAB_DWS_LOAD_PASS') {
        throw "AutoCAD reported an invalid DWS load marker: $markerValue"
    }

    for ($attempt = 0; $attempt -lt 80; $attempt++) {
        try {
            $validationCommands = [string](Invoke-AutoCadCom -Description 'waiting for the DWS load command to finish' `
                -Attempts 8 -DelayMilliseconds 250 -Operation {
                    $validationDocument.GetVariable('CMDNAMES')
                })
            if ([string]::IsNullOrWhiteSpace($validationCommands)) { break }
        }
        catch { }
        Start-Sleep -Milliseconds 250
    }
    $validationCommands = [string](Invoke-AutoCadCom -Description 'confirming that the DWS load command finished' `
        -Operation { $validationDocument.GetVariable('CMDNAMES') })
    if (-not [string]::IsNullOrWhiteSpace($validationCommands)) {
        throw 'AutoCAD remained busy after writing the DWS success marker.'
    }

    Invoke-AutoCadCom -Description 'closing the disposable DWS validation drawing' -Operation {
        $validationDocument.Close($false)
    }
    [Runtime.InteropServices.Marshal]::ReleaseComObject($validationDocument) | Out-Null
    $validationDocument = $null
    if ($null -ne $originalDocument) {
        Invoke-AutoCadCom -Description 'restoring the original active AutoCAD document' -Operation {
            $originalDocument.Activate()
        }
    }
    [PSCustomObject]@{
        Status = 'PASS'
        ExecutionMode = 'attached_desktop'
        AutoCadVersion = $autoCadVersion
        OriginalDocument = $originalPath
        ValidationCopy = $drawingPath
        ActualDwsLoad = $true
    } | ConvertTo-Json -Compress
}
finally {
    if ($null -ne $validationDocument) {
        try {
            Invoke-AutoCadCom -Description 'closing the disposable validation drawing during cleanup' `
                -Attempts 20 -DelayMilliseconds 250 -Operation { $validationDocument.Close($false) }
        } catch { }
        try { [Runtime.InteropServices.Marshal]::ReleaseComObject($validationDocument) | Out-Null } catch { }
    }
    if ($null -ne $originalDocument) {
        try {
            Invoke-AutoCadCom -Description 'restoring the original document during cleanup' `
                -Attempts 20 -DelayMilliseconds 250 -Operation { $originalDocument.Activate() }
        } catch { }
        try { [Runtime.InteropServices.Marshal]::ReleaseComObject($originalDocument) | Out-Null } catch { }
    }
    if ($null -ne $documents) {
        try { [Runtime.InteropServices.Marshal]::ReleaseComObject($documents) | Out-Null } catch { }
    }
    if ($null -ne $application) {
        try { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($application) | Out-Null } catch { }
    }
}
