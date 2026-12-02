function Get-LayerLabAutoCadRoot {
    if (-not [string]::IsNullOrWhiteSpace($env:LAYERLAB_AUTOCAD_ROOT)) {
        return (Get-Item -LiteralPath ($env:LAYERLAB_AUTOCAD_ROOT.Trim()) -ErrorAction Stop).FullName
    }
    $programFiles = $env:ProgramW6432
    if (-not $programFiles) { $programFiles = $env:ProgramFiles }
    Join-Path $programFiles 'Autodesk\AutoCAD 2026'
}

function Get-LayerLabAutoCadLanguage {
    $language = $env:LAYERLAB_AUTOCAD_LANGUAGE
    if ([string]::IsNullOrWhiteSpace($language)) { return 'cht' }
    if ($language -notmatch '^[a-zA-Z]{2,8}(-[a-zA-Z]{2,8})?$') {
        throw 'LAYERLAB_AUTOCAD_LANGUAGE is not a valid Core Console language code.'
    }
    return $language
}

function Enter-LayerLabNative {
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    try {
        $mutex = [System.Threading.Mutex]::new($false, "Global\LayerLab.AutoCAD.2026.$($identity.User.Value)")
    }
    finally {
        $identity.Dispose()
    }
    try {
        if (-not $mutex.WaitOne(0)) {
            $mutex.Dispose()
            [Console]::Error.WriteLine('LayerLab AutoCAD is busy.')
            exit 75
        }
    }
    catch [System.Threading.AbandonedMutexException] {
        # WaitOne grants ownership when the previous owner exited unexpectedly.
    }
    return $mutex
}

function Exit-LayerLabNative([System.Threading.Mutex]$Mutex) {
    try { $Mutex.ReleaseMutex() }
    finally { $Mutex.Dispose() }
}

function Initialize-LayerLabPlugin([string]$ProjectRoot, [string]$PluginPath) {
    $buildRoot = Get-LayerLabAutoCadRoot
    $stamp = Join-Path (Split-Path -Parent $PluginPath) '.autocad-root'
    if ((Test-Path -LiteralPath $PluginPath) -and (Test-Path -LiteralPath $stamp) -and
        ((Get-Content -LiteralPath $stamp -Raw).Trim() -eq $buildRoot)) {
        $pluginTime = (Get-Item -LiteralPath $PluginPath).LastWriteTimeUtc
        $modified = Get-ChildItem -LiteralPath $ProjectRoot -File | Where-Object {
            $_.Extension -in @('.cs', '.csproj') -and $_.LastWriteTimeUtc -gt $pluginTime
        }
        if (-not $modified) { return }
    }
    dotnet build (Join-Path $ProjectRoot 'LayerLab.NativeLayerExport.csproj') -c Release --no-incremental --nologo
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $PluginPath)) {
        throw 'LayerLab native adapter build failed.'
    }
}

function Wait-FileReleased([string]$Path, [string]$Stage) {
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        try {
            $probe = [System.IO.File]::Open($Path, 'Open', 'ReadWrite', 'None')
            $probe.Dispose()
            return
        }
        catch [System.IO.IOException] {
            Start-Sleep -Milliseconds 250
        }
    }
    throw "$Path remained locked after the $Stage AutoCAD process exited."
}

$layerLabRestoreTrust = @'
(if (and ll-profile ll-before ll-added (= ll-profile (getvar "CPROFILE")))
  (progn
    (if (= ll-added (getvar "TRUSTEDPATHS")) (setvar "TRUSTEDPATHS" ll-before))
    (if (= ll-before (getvar "TRUSTEDPATHS"))
      (if (setq ll-file (open (getenv "LAYERLAB_TRUST_RESTORED") "w"))
        (progn (write-line "RESTORED" ll-file) (close ll-file))))))
'@

function Write-LayerLabNativeScript([string]$Path, [string]$Command) {
    $load = @'
(progn
  (setq ll-profile (getvar "CPROFILE") ll-before (getvar "TRUSTEDPATHS")
        ll-dir (getenv "LAYERLAB_PLUGIN_DIRECTORY")
        ll-added (if (= ll-before "") ll-dir (strcat ll-before ";" ll-dir)))
  (if (setq ll-file (open (getenv "LAYERLAB_TRUST_JOURNAL") "w"))
    (progn
      (write-line ll-profile ll-file)
      (write-line ll-before ll-file)
      (write-line ll-added ll-file)
      (close ll-file)
      (setvar "TRUSTEDPATHS" ll-added)
      (setq ll-load (vl-catch-all-apply
        (function (lambda () (command "_.NETLOAD" (getenv "LAYERLAB_PLUGIN_PATH")))) nil))
      {RESTORE}
      (if (vl-catch-all-error-p ll-load) (princ (vl-catch-all-error-message ll-load)))))
  (princ))
'@
    $load = $load.Replace('{RESTORE}', $layerLabRestoreTrust) -replace '\r?\n\s*', ' '
    [System.IO.File]::WriteAllLines($Path, @($load, $Command, '_.QUIT'), [System.Text.UTF8Encoding]::new($false))
}

function Start-LayerLabCoreConsole([string]$Drawing, [string]$Script, [string]$LogPrefix) {
    $arguments = @('/i', ('"' + $Drawing + '"'), '/s', ('"' + $Script + '"'), '/l', (Get-LayerLabAutoCadLanguage))
    Start-Process -FilePath $coreConsole -ArgumentList $arguments -WindowStyle Hidden -PassThru `
        -WorkingDirectory (Split-Path -Parent $Script) `
        -RedirectStandardOutput ($LogPrefix + '.stdout.log') -RedirectStandardError ($LogPrefix + '.stderr.log')
}

function Stop-LayerLabCoreConsole([System.Diagnostics.Process]$Process) {
    if (-not $Process.HasExited) {
        try { $Process.Kill() }
        catch [System.InvalidOperationException] {
            if (-not $Process.HasExited) { throw }
        }
        if (-not $Process.WaitForExit(5000)) { throw 'Owned AutoCAD process did not exit.' }
    }
}

function Restore-LayerLabTrust([string]$Source, [string]$Journal) {
    if (-not (Test-Path -LiteralPath $Journal) -or (Test-Path -LiteralPath $env:LAYERLAB_TRUST_RESTORED)) { return }
    $repairName = 'trust-recovery-' + [System.Guid]::NewGuid().ToString('N').Substring(0, 8) + '.scr'
    $repairScript = Join-Path (Split-Path -Parent $Journal) $repairName
    $repair = @'
(progn
  (if (setq ll-file (open (getenv "LAYERLAB_TRUST_JOURNAL") "r"))
    (progn
      (setq ll-profile (read-line ll-file) ll-before (read-line ll-file) ll-added (read-line ll-file))
      (close ll-file)
      {RESTORE}))
  (princ))
'@
    $repair = $repair.Replace('{RESTORE}', $layerLabRestoreTrust) -replace '\r?\n\s*', ' '
    [System.IO.File]::WriteAllLines($repairScript, @($repair, '_.QUIT'), [System.Text.UTF8Encoding]::new($false))
    $process = Start-LayerLabCoreConsole $Source $repairScript $repairScript
    try { [void]$process.WaitForExit(45000) }
    finally {
        try { Stop-LayerLabCoreConsole $process }
        finally { $process.Dispose() }
    }
    if (-not (Test-Path -LiteralPath $env:LAYERLAB_TRUST_RESTORED)) {
        throw "AutoCAD TRUSTEDPATHS could not be safely reconciled. Inspect the current profile and $Journal."
    }
}

function Invoke-CoreConsole(
    [string]$Drawing,
    [string]$Script,
    [string]$SuccessMarker = '',
    [int]$TimeoutSeconds = 300,
    [string]$LogPrefix = $Script
) {
    $journal = $Script + '.' + [System.Guid]::NewGuid().ToString('N') + '.trust'
    $stageMarker = $journal + '.pass'
    $env:LAYERLAB_PLUGIN_PATH = $pluginPath.Replace('\', '/')
    $env:LAYERLAB_PLUGIN_DIRECTORY = Split-Path -Parent $pluginPath
    $env:LAYERLAB_TRUST_JOURNAL = $journal.Replace('\', '/')
    $env:LAYERLAB_TRUST_RESTORED = $env:LAYERLAB_TRUST_JOURNAL + '.restored'
    $env:LAYERLAB_STAGE_PASS = $stageMarker
    $process = $null
    try {
        $process = Start-LayerLabCoreConsole $Drawing $Script $LogPrefix
        $null = $process.Handle
        if (-not $SuccessMarker) {
            [ordered]@{
                pid = $process.Id
                started_utc = [DateTime]::UtcNow.ToString('o')
                executable = $coreConsole
                timeout_seconds = $TimeoutSeconds
            } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path (Split-Path -Parent $Script) 'process.json') -Encoding utf8
            if (-not $process.WaitForExit($TimeoutSeconds * 1000)) { throw 'Owned native scan process timed out.' }
            if ($process.ExitCode -ne 0) { throw "AutoCAD native scan failed with exit code $($process.ExitCode)." }
        }
        else {
            $timer = [System.Diagnostics.Stopwatch]::StartNew()
            while (-not $process.HasExited -and $timer.Elapsed.TotalSeconds -lt $TimeoutSeconds) {
                if (Test-Path -LiteralPath $stageMarker) { break }
                Start-Sleep -Milliseconds 250
            }
            if (-not (Test-Path -LiteralPath $stageMarker) -or
                [System.IO.File]::ReadAllText($stageMarker) -cne $SuccessMarker) {
                $code = if ($process.HasExited) { $process.ExitCode } else { 'timeout' }
                throw "AutoCAD stage did not emit success marker '$SuccessMarker' (exit $code)."
            }
            [void]$process.WaitForExit(20000)
        }
        return 0
    }
    finally {
        try {
            if ($process) {
                try { Stop-LayerLabCoreConsole $process }
                finally { $process.Dispose() }
                Restore-LayerLabTrust $env:LAYERLAB_SOURCE_PATH $journal
            }
        }
        finally {
            Remove-Item Env:LAYERLAB_PLUGIN_PATH,Env:LAYERLAB_PLUGIN_DIRECTORY,Env:LAYERLAB_TRUST_JOURNAL,Env:LAYERLAB_TRUST_RESTORED,Env:LAYERLAB_STAGE_PASS -ErrorAction SilentlyContinue
        }
    }
}
