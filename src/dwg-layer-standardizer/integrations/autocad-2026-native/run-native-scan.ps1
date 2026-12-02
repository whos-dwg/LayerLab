param(
    [Parameter(Mandatory = $true)]
    [string]$Source,

    [string]$Standard,

    [Parameter(Mandatory = $true)]
    [string]$OutFolder,

    [switch]$IncludeObjects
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

function Get-LayerLabPython([string]$Package) {
    if (-not [string]::IsNullOrWhiteSpace($env:LAYERLAB_PYTHON)) {
        $configured = $env:LAYERLAB_PYTHON.Trim()
        if (-not (Test-Path -LiteralPath $configured -PathType Leaf)) {
            throw "LAYERLAB_PYTHON does not identify an executable file: $configured"
        }
        return (Resolve-Path -LiteralPath $configured).Path
    }

    $python = Join-Path $Package '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $python -PathType Leaf) { return $python }
    $parent = Split-Path -Parent $Package
    if ((Split-Path -Leaf $parent) -eq 'src') {
        $python = Join-Path (Split-Path -Parent $parent) '.venv\Scripts\python.exe'
        if (Test-Path -LiteralPath $python -PathType Leaf) { return $python }
    }
    return (Get-Command python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
}

. (Join-Path $PSScriptRoot 'native-common.ps1')

$nativeMutex = Enter-LayerLabNative
try {
    $sourcePath = (Resolve-Path -LiteralPath $Source).Path
    $standardPath = if ($Standard) { (Resolve-Path -LiteralPath $Standard).Path }
    $projectRoot = $PSScriptRoot
    $pluginPath = Join-Path $projectRoot 'bin\Release\net10.0-windows\LayerLab.NativeLayerExport.dll'
    $coreConsole = Join-Path (Get-LayerLabAutoCadRoot) 'accoreconsole.exe'

    if (-not (Test-Path -LiteralPath $coreConsole)) {
        throw "AutoCAD 2026 Core Console not found: $coreConsole"
    }

    Initialize-LayerLabPlugin $projectRoot $pluginPath

    $outPath = [System.IO.Path]::GetFullPath($OutFolder)
    if (Test-Path -LiteralPath $outPath) {
        throw "Output folder already exists: $outPath"
    }
    [System.IO.Directory]::CreateDirectory($outPath) | Out-Null

    $inventoryPath = Join-Path $outPath (([System.IO.Path]::GetFileNameWithoutExtension($sourcePath)) + '.native.inventory.json')
    $scriptPath = Join-Path $outPath 'scan.generated.scr'
    Write-LayerLabNativeScript $scriptPath 'LAYERLABSCANNATIVE'

    $before = Get-Sha256 $sourcePath
    $env:LAYERLAB_SOURCE_PATH = $sourcePath
    $env:LAYERLAB_INVENTORY_OUT = $inventoryPath

    $objectsPath = Join-Path $outPath 'objects.json'
    if ($IncludeObjects) {
        $env:LAYERLAB_OBJECTS_OUT = $objectsPath
    }
    else {
        Remove-Item Env:LAYERLAB_OBJECTS_OUT -ErrorAction SilentlyContinue
    }

    try {
        $null = Invoke-CoreConsole -Drawing $sourcePath -Script $scriptPath -TimeoutSeconds 180 `
            -LogPrefix (Join-Path $outPath 'core')
    }
    finally {
        Remove-Item Env:LAYERLAB_SOURCE_PATH,Env:LAYERLAB_INVENTORY_OUT,Env:LAYERLAB_OBJECTS_OUT -ErrorAction SilentlyContinue
    }
    $after = Get-Sha256 $sourcePath

    if ($before -ne $after) {
        throw 'Source SHA-256 changed during read-only scan.'
    }
    if (-not (Test-Path -LiteralPath $inventoryPath)) {
        throw 'Native scan did not produce the inventory.'
    }

    if ($IncludeObjects -and -not (Test-Path -LiteralPath $objectsPath)) {
        throw 'Native scan did not produce requested object evidence.'
    }

    $result = [ordered]@{
        Status = 'PASS'
        SourceUnchanged = $true
        SourceSha256 = $after
        Inventory = $inventoryPath
        AuditScript = $scriptPath
    }
}
finally {
    Exit-LayerLabNative $nativeMutex
}

if ($standardPath) {
    $package = Split-Path -Parent (Split-Path -Parent $projectRoot)
    $python = Get-LayerLabPython $package
    $suggestionsPath = Join-Path $outPath (([System.IO.Path]::GetFileNameWithoutExtension($sourcePath)) + '.native.suggestions.json')
    Push-Location -LiteralPath $package
    try {
        & $python -B -m cadlayer.recognition $inventoryPath $standardPath $suggestionsPath
        if ($LASTEXITCODE -ne 0) { throw 'LayerLab rule suggestions failed.' }
    }
    finally {
        Pop-Location
    }
    $result['Suggestions'] = $suggestionsPath
}

[PSCustomObject]$result
