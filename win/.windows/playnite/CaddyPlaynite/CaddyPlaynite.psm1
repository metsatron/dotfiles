# Playnite loads this in Windows PowerShell 5.1. It writes three things for Caddy, in one folder
# of this Windows user: library.json, now.json, and nothing else. It opens no port.

function Get-CaddyFolder {
    $folder = $env:CADDY_PLAYNITE_FOLDER
    if (-not $folder) { $folder = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.caddy-playnite' }
    if (-not (Test-Path -LiteralPath $folder)) { New-Item -ItemType Directory -Path $folder | Out-Null }
    $folder
}

# Whole or not at all: whoever reads the file while it is written gets the old one.
function Write-CaddyFile($name, $value) {
    $path = Join-Path (Get-CaddyFolder) $name
    $text = ConvertTo-Json -InputObject $value -Depth 5 -Compress
    [IO.File]::WriteAllText("$path.part", $text, (New-Object Text.UTF8Encoding $false))
    Move-Item -LiteralPath "$path.part" -Destination $path -Force
}

function ConvertTo-UnixTime($date) {
    if ($null -eq $date -or $date.Year -lt 1971) { return $null }
    ([DateTimeOffset]$date).ToUnixTimeSeconds()
}

function Get-Names($items) {
    $names = @()
    foreach ($item in $items) { if ($item) { $names += [string]$item.Name } }
    , $names
}

function Get-CaddyGame($game) {
    $cover = $null
    if ($game.CoverImage -and $game.CoverImage -notmatch '^https?:') {
        $cover = $PlayniteApi.Database.GetFullFilePath($game.CoverImage)
        if (-not [IO.File]::Exists($cover)) { $cover = $null }
    }
    $roms = @()
    foreach ($rom in $game.Roms) { if ($rom -and $rom.Path) { $roms += [string]$PlayniteApi.ExpandGameVariables($game, $rom.Path) } }
    $source = $null
    if ($game.Source) { $source = [string]$game.Source.Name }
    $status = $null
    if ($game.CompletionStatus) { $status = [string]$game.CompletionStatus.Name }
    [ordered]@{
        id          = $game.Id.ToString()
        name        = $game.Name
        sort        = $game.SortingName
        store       = $game.PluginId.ToString()
        store_id    = $game.GameId
        source      = $source
        year        = $game.ReleaseYear
        installed   = $game.IsInstalled
        hidden      = $game.Hidden
        favorite    = $game.Favorite
        added       = ConvertTo-UnixTime $game.Added
        played      = ConvertTo-UnixTime $game.LastActivity
        playtime    = $game.Playtime
        status      = $status
        platforms   = Get-Names $game.Platforms
        genres      = Get-Names $game.Genres
        developers  = Get-Names $game.Developers
        publishers  = Get-Names $game.Publishers
        series      = Get-Names $game.Series
        categories  = Get-Names $game.Categories
        tags        = Get-Names $game.Tags
        features    = Get-Names $game.Features
        user_score  = $game.UserScore
        critic_score = $game.CriticScore
        description = $game.Description
        cover       = $cover
        roms        = $roms
    }
}

# now.json: which library.json is the newest, and what the last started game is doing.
$script:Now = [ordered]@{ library = 0; id = $null; name = $null; status = $null; at = 0; seconds = 0; process = 0; folder = $null }

function Write-CaddyNow { Write-CaddyFile 'now.json' $script:Now }

function Set-CaddyStatus($game, $status, $seconds, $process) {
    $script:Now.id = $game.Id.ToString()
    $script:Now.name = $game.Name
    $script:Now.status = $status
    $script:Now.at = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    $script:Now.seconds = $seconds
    if ($status -ne 'stopped') { $script:Now.process = $process }
    $script:Now.folder = $game.InstallDirectory
    Write-CaddyNow
}

function Send-CaddyLibrary {
    $games = New-Object System.Collections.ArrayList
    foreach ($game in $PlayniteApi.Database.Games) { [void]$games.Add((Get-CaddyGame $game)) }
    Write-CaddyFile 'library.json' ([ordered]@{ version = 1; games = $games.ToArray() })
    $script:Now.library = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    Write-CaddyNow
    $__logger.Info("Caddy: wrote $($games.Count) games")
}

function OnApplicationStarted { Send-CaddyLibrary }
function OnLibraryUpdated { Send-CaddyLibrary }
function OnGameInstalled { param($evnArgs) Send-CaddyLibrary }
function OnGameUninstalled { param($evnArgs) Send-CaddyLibrary }
function OnGameStarting { param($evnArgs) Set-CaddyStatus $evnArgs.Game 'starting' 0 0 }
function OnGameStarted { param($evnArgs) Set-CaddyStatus $evnArgs.Game 'running' 0 $evnArgs.StartedProcessId }
function OnGameStartupCancelled { param($evnArgs) Set-CaddyStatus $evnArgs.Game 'cancelled' 0 0 }
function OnGameStopped {
    param($evnArgs)
    Set-CaddyStatus $evnArgs.Game 'stopped' $evnArgs.ElapsedSeconds 0
    Send-CaddyLibrary                                    # play time and last played have changed
}

function GetMainMenuItems {
    param($menuArgs)
    $item = New-Object Playnite.SDK.Plugins.ScriptMainMenuItem
    $item.Description = 'Send the library to Caddy'
    $item.FunctionName = 'Send-CaddyLibraryFromMenu'
    $item.MenuSection = '@'
    $item
}
function Send-CaddyLibraryFromMenu { param($menuArgs) Send-CaddyLibrary }
