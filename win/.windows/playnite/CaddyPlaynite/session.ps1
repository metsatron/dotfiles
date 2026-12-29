# The one entry "Playnite via Caddy" of Sunshine runs this: "start" as its command, "stop" as its undo command.
param([Parameter(Mandatory = $true)][ValidateSet('start', 'stop')][string]$Do)
$ErrorActionPreference = 'Stop'

$folder = $env:CADDY_PLAYNITE_FOLDER
if (-not $folder) { $folder = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.caddy-playnite' }
$request = Join-Path $folder 'request.json'
$session = Join-Path $folder 'session.json'
$now = Join-Path $folder 'now.json'

function Read-Json($path) {
    try { [IO.File]::ReadAllText($path) | ConvertFrom-Json } catch { $null }
}

# Through Explorer, so that Playnite is no child of Sunshine: Sunshine ends its children with the
# stream, and Playnite may be writing its library then.
function Open-Link($link) {
    $open = $env:CADDY_PLAYNITE_OPEN
    if (-not $open) { $open = 'explorer.exe' }
    Start-Process -FilePath $open -ArgumentList $link
}

function Start-Session {
    $wanted = $null
    # Written a moment ago, by this machine's clock. An older one belongs to a stream that never opened.
    if ((Test-Path -LiteralPath $request) -and ((Get-Date) - (Get-Item -LiteralPath $request).LastWriteTime).TotalMinutes -lt 3) {
        $wanted = Read-Json $request
    }
    Remove-Item -LiteralPath $request -Force -ErrorAction SilentlyContinue
    $id = [Guid]::Empty
    if (-not $wanted -or -not [Guid]::TryParse([string]$wanted.id, [ref]$id)) {
        Open-Link 'playnite://playnite/restore'          # opened from Moonlight itself: show Playnite
        while ($true) { Start-Sleep -Seconds 3600 }      # until the stream is ended
    }

    $since = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    $text = ConvertTo-Json -Compress -InputObject ([ordered]@{ id = $id.ToString(); name = [string]$wanted.name; since = $since })
    [IO.File]::WriteAllText($session, $text, (New-Object Text.UTF8Encoding $false))
    Open-Link "playnite://playnite/start/$id"

    # When this ends, Sunshine ends the stream. A launcher that hands over to the real game and
    # leaves looks like a game of a few seconds, so the stream stays open after one of those.
    while ($true) {
        Start-Sleep -Milliseconds 500
        $state = Read-Json $now
        if (-not $state -or $state.id -ne $id.ToString() -or $state.at -lt $since) { continue }
        if ($state.status -eq 'cancelled' -or ($state.status -eq 'stopped' -and $state.seconds -ge 30)) { break }
    }
    Remove-Item -LiteralPath $session -Force
}

# The game's own process, what it started, and what runs from its folder.
function Get-GameProcess($state) {
    $ids = @{}
    if ($state.process -gt 0) {
        $ids[[int]$state.process] = $true
        $all = @(Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId, CreationDate -ErrorAction SilentlyContinue)
        $start = ($all | Where-Object { $_.ProcessId -eq $state.process }).CreationDate
        $all = @($all | Where-Object { $start -and $_.CreationDate -ge $start })   # Windows uses numbers again
        do {
            $more = @($all | Where-Object { $ids.ContainsKey([int]$_.ParentProcessId) -and -not $ids.ContainsKey([int]$_.ProcessId) })
            foreach ($child in $more) { $ids[[int]$child.ProcessId] = $true }
        } while ($more.Count)
    }
    $inside = $null
    if ($state.folder) {
        $inside = ([string]$state.folder).TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
        if (@($inside -split '[\\/]').Count -lt 4) { $inside = $null }          # C:\Games\ is no game's own folder
    }
    Get-Process | Where-Object {
        $_.ProcessName -notmatch '^(Playnite|sunshine|apollo|explorer)' -and (
            $ids.ContainsKey($_.Id) -or
            ($inside -and $_.Path -and $_.Path.StartsWith($inside, [StringComparison]::OrdinalIgnoreCase)))
    }
}

# After the game has ended by itself there is no session left, and this does nothing. It has work
# only when "Quit" was chosen in Moonlight or Caddy while the game runs.
function Stop-Session {
    $mine = Read-Json $session
    Remove-Item -LiteralPath $session -Force -ErrorAction SilentlyContinue
    $state = Read-Json $now
    if (-not $mine -or -not $state -or $state.id -ne $mine.id -or $state.status -notin 'starting', 'running') { return }
    $running = @(Get-GameProcess $state)
    foreach ($process in $running) { try { [void]$process.CloseMainWindow() } catch { } }
    foreach ($second in 1..10) {
        if (-not @($running | Where-Object { -not $_.HasExited }).Count) { return }
        Start-Sleep -Seconds 1
    }
    foreach ($process in $running) { Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue }
}

if ($Do -eq 'start') { Start-Session } else { Stop-Session }
