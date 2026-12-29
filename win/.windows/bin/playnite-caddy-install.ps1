<#
Puts the Caddy add-on into Playnite and one entry, "Playnite via Caddy", into Sunshine's list of
applications. Run it in an administrator's PowerShell, as the Windows user who plays. Run it again
after an update. It installs no program.
#>
param(
    [string]$PlayniteData = (Join-Path $env:APPDATA 'Playnite'),   # a portable Playnite: its own folder
    [string]$AppsJson                                              # found by itself for Sunshine and its forks
)
$ErrorActionPreference = 'Stop'
$name = 'Playnite via Caddy'

if (-not (Test-Path -LiteralPath $PlayniteData)) { throw "No Playnite in $PlayniteData. Name its folder with -PlayniteData." }
if (-not $AppsJson) {
    $found = @('Sunshine', 'Apollo', 'Vibeshine', 'Vibepollo' | ForEach-Object { Join-Path $env:ProgramFiles "$_\config\apps.json" } | Where-Object { Test-Path -LiteralPath $_ })
    if ($found.Count -ne 1) { throw "Found $($found.Count) apps.json files. Name the right one with -AppsJson." }
    $AppsJson = $found[0]
}
$list = [IO.File]::ReadAllText($AppsJson) | ConvertFrom-Json       # before anything is changed

$from = Join-Path $PSScriptRoot '..\playnite\CaddyPlaynite'
$to = Join-Path $PlayniteData 'Extensions\CaddyPlaynite'
New-Item -ItemType Directory -Path $to -Force | Out-Null
Copy-Item -Path (Join-Path $from '*') -Destination $to -Force
Write-Host "Add-on: $to"

$run = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}" {1}'
$script = Join-Path $to 'session.ps1'
$old = @($list.apps | Where-Object { $_.name -eq $name })
$entry = [ordered]@{
    'name'        = $name
    'cmd'         = $run -f $script, 'start'
    'prep-cmd'    = @([ordered]@{ do = ''; undo = $run -f $script, 'stop' })
    'auto-detach' = $false
    'wait-all'    = $false
}
if ($old.Count -and $old[0].uuid) { $entry['uuid'] = $old[0].uuid }  # Apollo's own name for the entry
$list.apps = @(@($list.apps | Where-Object { $_.name -ne $name }) + [pscustomobject]$entry)
$backup = "$AppsJson.$(Get-Date -Format yyyyMMdd-HHmmss).bak"
Copy-Item -LiteralPath $AppsJson -Destination $backup
[IO.File]::WriteAllText($AppsJson, (ConvertTo-Json -InputObject $list -Depth 20), (New-Object Text.UTF8Encoding $false))
Write-Host "Entry:  $AppsJson (the old list is in $backup)"

Write-Host 'Now restart Playnite, and restart the Sunshine (or Apollo) service. That ends a running stream.'
