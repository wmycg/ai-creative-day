param(
    [Parameter(Mandatory=$true)][string]$JobDir,
    [Parameter(Mandatory=$true)][ValidatePattern('^6000\.3\.\d{1,5}f\d{1,3}$')][string]$Version,
    [Parameter(Mandatory=$true)][ValidateRange(1,86400)][int]$TimeoutSeconds
)
$ErrorActionPreference = 'Stop'
$vmName = $env:UNITY_VM_NAME
$checkpointName = $env:UNITY_VM_CHECKPOINT
$credential = Import-Clixml -LiteralPath $env:UNITY_VM_CREDENTIAL
if ($credential -isnot [System.Management.Automation.PSCredential]) { throw 'Invalid guest credential.' }
$editorRoot = $env:UNITY_VM_EDITOR_ROOT
if (-not $editorRoot) { $editorRoot = 'C:\Program Files\Unity\Hub\Editor' }
$python = $env:UNITY_VM_PYTHON
if (-not $python) { $python = 'python.exe' }
$vm = Get-VM -Name $vmName
if (@($vm).Count -ne 1 -or $vm.Name -ne $vmName -or $vm.State -ne 'Off') {
    throw 'The dedicated Unity worker VM must be powered off before the job.'
}
$checkpoint = @(Get-VMSnapshot -VM $vm -Name $checkpointName)
if ($checkpoint.Count -ne 1 -or $checkpoint[0].Name -ne $checkpointName) { throw 'Expected exactly one clean worker checkpoint.' }

$session = $null
$remote = $null
try {
    Restore-VMSnapshot -VMSnapshot $checkpoint[0] -Confirm:$false
    if ((Get-VM -Id $vm.Id).State -ne 'Off') { throw 'Use a checkpoint taken while the VM was powered off.' }
    foreach ($adapter in (Get-VMNetworkAdapter -VM $vm)) {
        if ($adapter.SwitchName -and (-not $env:UNITY_VM_SWITCH -or $adapter.SwitchName -cne $env:UNITY_VM_SWITCH)) {
            throw 'Worker VM is connected to an unapproved switch.'
        }
    }
    Start-VM -VM $vm | Out-Null
    $bootLimit = (Get-Date).AddMinutes(3)
    while (-not $session) {
        try { $session = New-PSSession -VMId $vm.Id -Credential $credential }
        catch { if ((Get-Date) -ge $bootLimit) { throw }; Start-Sleep -Seconds 3 }
    }

    $guestDir = 'C:\UnityPortalJobs\' + [guid]::NewGuid().ToString('N')
    $guestPackage = Join-Path $guestDir 'unity_portal'
    Invoke-Command -Session $session -ArgumentList $guestPackage -ScriptBlock {
        param($directory)
        New-Item -Path $directory -ItemType Directory -ErrorAction Stop | Out-Null
    }
    foreach ($name in @('archive.py', 'guest.py', 'unity_build.cs', 'web_template.html')) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination (Join-Path $guestPackage $name) -ToSession $session
    }
    Copy-Item -LiteralPath (Join-Path $JobDir 'source.zip') -Destination (Join-Path $guestDir 'source.zip') -ToSession $session
    $remote = Invoke-Command -Session $session -AsJob -ArgumentList $guestDir,$python,$editorRoot,$Version,$TimeoutSeconds -ScriptBlock {
        param($directory, $pythonExe, $editor, $version, $seconds)
        Set-Location -LiteralPath $directory
        & $pythonExe -B -m unity_portal.guest --work $directory --editor-root $editor --version $version --timeout $seconds
        if ($LASTEXITCODE -notin @(0, 1)) { throw "Guest Python exited with code $LASTEXITCODE." }
    }
    $completed = Wait-Job -Job $remote -Timeout ($TimeoutSeconds + 90)
    if ($completed) { Receive-Job -Job $remote }
    else { Write-Warning 'The guest build exceeded its time limit.'; Stop-Job -Job $remote }

    foreach ($name in @('guest.log', 'editor.log', 'result.json', 'build.zip')) {
        $source = Join-Path $guestDir $name
        $limit = switch ($name) { 'result.json' { 32KB }; 'build.zip' { 25GB }; default { 256MB } }
        $exists = Invoke-Command -Session $session -ArgumentList $source,$limit -ScriptBlock {
            param($path, $maxSize)
            $item = Get-Item -LiteralPath $path -ErrorAction SilentlyContinue
            if (-not $item) { return $false }
            if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'Not a regular guest output file.'
            }
            if ($item.Length -gt $maxSize) { throw 'Guest output exceeds its size limit.' }
            return $true
        }
        if ($exists) { Copy-Item -LiteralPath $source -Destination (Join-Path $JobDir $name) -FromSession $session }
    }
    if (-not $completed -or -not (Test-Path -LiteralPath (Join-Path $JobDir 'result.json') -PathType Leaf)) {
        throw 'Worker did not produce a complete build report.'
    }
}
finally {
    try {
        if ($remote) { Remove-Job -Job $remote -Force -ErrorAction SilentlyContinue }
        if ($session) { Remove-PSSession -Session $session -ErrorAction SilentlyContinue }
    }
    finally {
        if ((Get-VM -Id $vm.Id).State -ne 'Off') { Stop-VM -VM $vm -TurnOff -Force -Confirm:$false }
        Restore-VMSnapshot -VMSnapshot $checkpoint[0] -Confirm:$false
        if ((Get-VM -Id $vm.Id).State -ne 'Off') { throw 'Unity worker cleanup did not restore an offline VM.' }
    }
}
