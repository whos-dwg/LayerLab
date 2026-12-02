param(
    [Parameter(Mandatory = $true)]
    [string]$Source,

    [Parameter(Mandatory = $true)]
    [string]$Mapping,

    [Parameter(Mandatory = $true)]
    [string]$Standard,

    [Parameter(Mandatory = $true)]
    [string]$OutFolder
)

$ErrorActionPreference = 'Stop'

function Get-Sha256([string]$Path) {
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try { return -join ($sha.ComputeHash($stream) | ForEach-Object { $_.ToString('X2') }) }
        finally { $sha.Dispose() }
    }
    finally { $stream.Dispose() }
}

. (Join-Path $PSScriptRoot 'native-common.ps1')

$nativeMutex = Enter-LayerLabNative
try {
    $sourcePath = (Resolve-Path -LiteralPath $Source).Path
    $mappingPath = (Resolve-Path -LiteralPath $Mapping).Path
    $standardPath = (Resolve-Path -LiteralPath $Standard).Path
    $projectRoot = $PSScriptRoot
    $pluginPath = Join-Path $projectRoot 'bin\Release\net10.0-windows\LayerLab.NativeLayerExport.dll'
    $coreConsole = Join-Path (Get-LayerLabAutoCadRoot) 'accoreconsole.exe'

    if ([System.IO.Path]::GetExtension($sourcePath) -ine '.dwg') {
        throw 'Native conversion requires a .dwg source.'
    }
    if (-not (Test-Path -LiteralPath $coreConsole)) {
        throw "AutoCAD 2026 Core Console not found: $coreConsole"
    }

    Initialize-LayerLabPlugin $projectRoot $pluginPath

    $outPath = [System.IO.Path]::GetFullPath($OutFolder)
    if (Test-Path -LiteralPath $outPath) {
        throw "Output folder already exists: $outPath"
    }
    [System.IO.Directory]::CreateDirectory($outPath) | Out-Null

    $baseName = [System.IO.Path]::GetFileNameWithoutExtension($sourcePath)
    $outputDwg = Join-Path $outPath ($baseName + '_standardized.dwg')
    $expectationPath = Join-Path $outPath 'write-expectation.json'
    $validationPath = Join-Path $outPath 'validation.json'
    $receiptPath = Join-Path $outPath 'mapping.json'
    $tracePath = Join-Path $outPath 'native-writer.trace.log'
    $scriptPath = Join-Path $outPath 'convert.generated.scr'
    $cleanupScriptPath = Join-Path $outPath 'cleanup-mapped-sources.generated.scr'
    $validateScriptPath = Join-Path $outPath 'validate.generated.scr'
    Write-LayerLabNativeScript $scriptPath 'LAYERLABCONVERTNATIVE'
    Write-LayerLabNativeScript $cleanupScriptPath 'LAYERLABCLEANUPMAPPEDSOURCES'
    Write-LayerLabNativeScript $validateScriptPath 'LAYERLABVALIDATENATIVE'

    $before = Get-Sha256 $sourcePath
    $env:LAYERLAB_SOURCE_PATH = $sourcePath
    $env:LAYERLAB_MAPPING_PATH = $mappingPath
    $env:LAYERLAB_STANDARD_PATH = $standardPath
    $env:LAYERLAB_OUTPUT_PATH = $outputDwg
    $env:LAYERLAB_EXPECTATION_OUT = $expectationPath
    $env:LAYERLAB_VALIDATION_OUT = $validationPath
    $env:LAYERLAB_RECEIPT_OUT = $receiptPath
    $env:LAYERLAB_TRACE_OUT = $tracePath

    try {
        $writeExitCode = Invoke-CoreConsole -Drawing $sourcePath -Script $scriptPath -SuccessMarker 'command:stage1-pass'
        if ($writeExitCode -ne 0) {
            throw "AutoCAD native DWG write stage failed with exit code $writeExitCode."
        }
        foreach ($required in @($outputDwg, $expectationPath)) {
            if (-not (Test-Path -LiteralPath $required)) {
                throw "Native write stage did not produce required output: $required"
            }
        }

        Wait-FileReleased -Path $outputDwg -Stage 'write-stage'

        $cleanupExitCode = Invoke-CoreConsole -Drawing $outputDwg -Script $cleanupScriptPath `
            -SuccessMarker 'cleanup:pass'
        if ($cleanupExitCode -ne 0) {
            throw "AutoCAD mapped-source cleanup stage failed with exit code $cleanupExitCode."
        }
        Wait-FileReleased -Path $outputDwg -Stage 'mapped-source cleanup'

        $validateExitCode = Invoke-CoreConsole -Drawing $outputDwg -Script $validateScriptPath -SuccessMarker 'validate:pass'
        if ($validateExitCode -ne 0) {
            throw "AutoCAD native DWG reopen/validation stage failed with exit code $validateExitCode."
        }
    }
    catch {
        Remove-Item -LiteralPath $outputDwg,$validationPath,$receiptPath -Force -ErrorAction SilentlyContinue
        throw
    }
    finally {
        Remove-Item Env:LAYERLAB_SOURCE_PATH,Env:LAYERLAB_MAPPING_PATH,Env:LAYERLAB_STANDARD_PATH,Env:LAYERLAB_OUTPUT_PATH,Env:LAYERLAB_EXPECTATION_OUT,Env:LAYERLAB_VALIDATION_OUT,Env:LAYERLAB_RECEIPT_OUT,Env:LAYERLAB_TRACE_OUT -ErrorAction SilentlyContinue
    }

    $after = Get-Sha256 $sourcePath
    if ($before -ne $after) {
        throw 'Source SHA-256 changed during native DWG conversion.'
    }
    foreach ($required in @($outputDwg, $expectationPath, $validationPath, $receiptPath)) {
        if (-not (Test-Path -LiteralPath $required)) {
            throw "Native conversion did not produce required output: $required"
        }
    }
    $validation = Get-Content -Raw -LiteralPath $validationPath | ConvertFrom-Json
    if ($validation.status -ne 'PASS' -or -not $validation.output.save_reopen -or -not $validation.non_layer_signature_match) {
        throw 'Native DWG validation report did not pass all gates.'
    }

    [PSCustomObject]@{
        Status = 'PASS'
        SourceUnchanged = $true
        SourceSha256 = $after
        Output = $outputDwg
        OutputSha256 = Get-Sha256 $outputDwg
        Mapping = $receiptPath
        Validation = $validationPath
        WriteExpectation = $expectationPath
        WriteScript = $scriptPath
        CleanupScript = $cleanupScriptPath
        ReopenValidationScript = $validateScriptPath
    }
}
finally {
    Exit-LayerLabNative $nativeMutex
}
