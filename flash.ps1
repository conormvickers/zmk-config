<#
Flash TOTEM boards (XIAO BLE, UF2 bootloader) one step at a time.

  powershell -File flash.ps1 -Steps reset,reset,reset,dongle,left,right   # full reinstall
  powershell -File flash.ps1 -Steps dongle                                # keymap change

For each step: waits for a UF2 drive (double-tap reset on the board), checks the
board's USB serial against -Serials so a file can't land on the wrong board,
copies the .uf2, and waits for the drive to go away.
"reset" = settings_reset (any board, but each board only once per run).
#>
param(
  [string[]]$Steps = @('dongle'),
  [hashtable]$Serials = @{          # role -> USB serial (same in ZMK and bootloader mode)
    dongle = 'D98D23E244063303'
    right  = 'D142D9623A207810'
    left   = 'A8DC75D6DD2AB6DF'
  },
  [int]$TimeoutSec = 900
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$files = @{
  reset  = 'settings_reset-xiao_ble.uf2'
  dongle = 'totem_dongle-xiao_ble.uf2'
  left   = 'totem_left-xiao_ble.uf2'
  right  = 'totem_right-xiao_ble.uf2'
}
function Log($m) { Write-Output ("[{0:HH:mm:ss}] {1}" -f (Get-Date), $m) }

# All orderings a 64-bit chip ID might be printed in (ZMK vs bootloader differ).
function Get-Variants($s) {
  $s = $s.ToUpper(); $v = @($s)
  if ($s.Length -eq 16) {
    $v += $s.Substring(8) + $s.Substring(0, 8)
    $b = for ($i = 14; $i -ge 0; $i -= 2) { $s.Substring($i, 2) }; $v += ($b -join '')
  }
  $v
}
function Get-Role($serial) {
  if (-not $serial) { return $null }
  foreach ($r in $Serials.Keys) {
    $p = $Serials[$r].ToUpper()
    foreach ($v in (Get-Variants $serial)) { if ($v.StartsWith($p)) { return $r } }
  }
  $null
}
function Get-UsbSerials {
  Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match '^USB\\VID_(2886|1D50|239A)&PID_[0-9A-F]{4}\\([0-9A-F]{12,})$' } |
    ForEach-Object { $Matches[2] }
}
function Get-Uf2Drive {
  foreach ($d in [IO.DriveInfo]::GetDrives()) {
    if ($d.DriveType -eq 'Removable' -and $d.IsReady -and (Test-Path (Join-Path $d.RootDirectory 'INFO_UF2.TXT'))) { return $d.RootDirectory.FullName }
  }
  $null
}

foreach ($s in $Steps) { if (-not $files[$s]) { throw "Unknown step '$s'" }; if (-not (Test-Path "$root\firmware\$($files[$s])")) { throw "Missing firmware\$($files[$s])" } }
$wiped = @{}
$i = 0
while ($i -lt $Steps.Count) {
  $step = $Steps[$i]; $n = $i + 1
  Log "STEP $n/$($Steps.Count): double-tap reset on $(if ($step -eq 'reset') {'any board not yet wiped'} else {"the $($step.ToUpper())"}) (flashes $($files[$step]))"
  $before = @(Get-UsbSerials)
  $end = (Get-Date).AddSeconds($TimeoutSec)
  while ($true) {
    if ((Get-Date) -gt $end) { Log "TIMEOUT on step $n ($step)"; exit 1 }
    $drive = Get-Uf2Drive
    if ($drive) { break }
    Start-Sleep -Milliseconds 500
  }
  Start-Sleep -Milliseconds 800
  $info = (Get-Content (Join-Path $drive 'INFO_UF2.TXT') -Raw) -replace '\s+', ' '
  # Bootloader serial: a 2886/239A device that appeared, else any present bootloader device.
  $now = @(Get-UsbSerials)
  $serial = ($now | Where-Object { $before -notcontains $_ } | Select-Object -First 1)
  if (-not $serial) {
    $serial = Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match '^USB\\VID_(2886|239A)&PID_[0-9A-F]{4}\\([0-9A-F]{12,})$' } | ForEach-Object { $Matches[2] } | Select-Object -First 1
  }
  $role = Get-Role $serial
  Log "  bootloader drive $drive serial=$serial known-as=$(if ($role) {$role} else {'?'}) [$info]"
  if ($step -ne 'reset' -and $role -and $role -ne $step) {
    Log "  REFUSED: this is the $($role.ToUpper()), expected the $($step.ToUpper()). Press reset once on it to leave the bootloader, then double-tap the right board."
    while (Get-Uf2Drive) { Start-Sleep -Milliseconds 500 }
    continue
  }
  if ($step -eq 'reset' -and $serial -and $wiped[$serial]) {
    Log "  REFUSED: this board was already wiped this run. Press reset once on it, then double-tap a different board."
    while (Get-Uf2Drive) { Start-Sleep -Milliseconds 500 }
    continue
  }
  Copy-Item "$root\firmware\$($files[$step])" $drive -ErrorAction SilentlyContinue
  if ($step -eq 'reset' -and $serial) { $wiped[$serial] = $true }
  while (Get-Uf2Drive) { Start-Sleep -Milliseconds 500 }
  Log "  FLASHED $step on $drive"
  Start-Sleep -Seconds 2
  $i++
}
Log "DONE"
