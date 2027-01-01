# The one entry "Playnite via Caddy" of Sunshine runs this: "start" as its command, "stop" as its undo
# command. On a machine that opens its own titles Caddy's tray helper runs "here", and "stop" as well.
param([Parameter(Mandatory = $true)][ValidateSet('start', 'here', 'stop')][string]$Do)
$ErrorActionPreference = 'Stop'

$folder = $env:CADDY_PLAYNITE_FOLDER
if (-not $folder) { $folder = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.caddy-playnite' }
$request = Join-Path $folder 'request.json'
$session = Join-Path $folder 'session.json'
$now = Join-Path $folder 'now.json'
$ways = Join-Path $folder 'ways.json'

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

function Start-Session($here) {
    $wanted = $null
    # Written a moment ago, by this machine's clock. An older one belongs to a stream that never opened.
    if ((Test-Path -LiteralPath $request) -and ((Get-Date) - (Get-Item -LiteralPath $request).LastWriteTime).TotalMinutes -lt 3) {
        $wanted = Read-Json $request
    }
    Remove-Item -LiteralPath $request -Force -ErrorAction SilentlyContinue
    $id = [Guid]::Empty
    if (-not $wanted -or -not [Guid]::TryParse([string]$wanted.id, [ref]$id)) {
        if ($here) { return }
        Open-Link 'playnite://playnite/restore'          # opened from Moonlight itself: show Playnite
        while ($true) { Start-Sleep -Seconds 3600 }      # until the stream is ended
    }

    # With several ways to start, a link without a number makes Playnite ask, on a screen that may
    # have no mouse. So the number of the wanted way comes from the newest list here.
    $link = "playnite://playnite/start/$id"
    $way = $null
    if ($wanted.option) {
        $way = (Read-Json $ways).($id.ToString()) | Where-Object { $_.key -ceq $wanted.option } | Select-Object -First 1
        if (-not $way) { return }                        # gone since the page was drawn: end the stream
        $link = "$link/$($way.index)"
    }
    $since = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    $text = ConvertTo-Json -Compress -InputObject ([ordered]@{
            id = $id.ToString(); name = [string]$wanted.name; since = $since
            option = $wanted.option; option_name = $way.name; kind = $way.kind })
    [IO.File]::WriteAllText($session, $text, (New-Object Text.UTF8Encoding $false))
    Open-Link $link

    # When this ends, Sunshine ends the stream, or the helper opens Caddy again. A launcher that hands
    # over to the real game and leaves looks like a game of a few seconds. After one of those what
    # runs in the game's folder counts. If nothing ever does, the stream stays open.
    $seen = $false
    $quiet = 0
    while ($true) {
        Start-Sleep -Milliseconds 500
        if ($here -and (Read-Json $session).since -ne $since) { return }          # ended, or another title took over
        $state = Read-Json $now
        if (-not $state -or $state.id -ne $id.ToString() -or $state.at -lt $since) { continue }
        if ($state.status -eq 'cancelled' -or ($state.status -eq 'stopped' -and $state.seconds -ge 30)) { break }
        if ($state.status -ne 'stopped') { $quiet = 0; continue }
        Start-Sleep -Seconds 2
        if (@(Get-GameProcess $state).Count) { $seen = $true; $quiet = 0 } else { $quiet += 2 }
        if (($seen -and $quiet -ge 10) -or ($here -and $quiet -ge 60)) { break }
    }
    Remove-Item -LiteralPath $session -Force
}

# The game's own process, what it started, and what runs from its folder.
function Get-GameProcess($state) {
    $ids = @{}
    if ($state.process -gt 0 -and $state.status -ne 'stopped') {      # its number may be another's by then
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
    if (-not $mine -or -not $state -or $state.id -ne $mine.id -or $state.status -eq 'cancelled') { return }
    $running = @(Get-GameProcess $state)
    foreach ($process in $running) { try { [void]$process.CloseMainWindow() } catch { } }
    foreach ($second in 1..10) {
        if (-not @($running | Where-Object { -not $_.HasExited }).Count) { return }
        Start-Sleep -Seconds 1
    }
    foreach ($process in $running) { Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue }
}

if ($Do -eq 'stop') { Stop-Session } else { Start-Session ($Do -eq 'here') }
