# Playnite loads this in Windows PowerShell 5.1. It writes three files for Caddy, in one folder
# of this Windows user: library.json, ways.json and now.json. It opens no port.

function Get-CaddyFolder {
    $folder = $env:CADDY_PLAYNITE_FOLDER
    if (-not $folder) { $folder = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.caddy-playnite' }
    if (-not (Test-Path -LiteralPath $folder)) { New-Item -ItemType Directory -Path $folder | Out-Null }
    $folder
}

# Whole or not at all: whoever reads the file while it is written gets the old one.
function Write-CaddyText($name, $text) {
    $path = Join-Path (Get-CaddyFolder) $name
    [IO.File]::WriteAllText("$path.part", $text, (New-Object Text.UTF8Encoding $false))
    Move-Item -LiteralPath "$path.part" -Destination $path -Force
}

function ConvertTo-CaddyJson($value) { ConvertTo-Json -InputObject $value -Depth 5 -Compress }

function ConvertTo-UnixTime($date) {
    if ($null -eq $date -or $date.Year -lt 1971) { return $null }
    ([DateTimeOffset]$date).ToUnixTimeSeconds()
}

function Get-Names($items) {
    $names = @()
    foreach ($item in $items) { if ($item) { $names += [string]$item.Name } }
    , $names
}

function Get-CaddyPicture($file) {
    if (-not $file -or $file -match '^https?:') { return $null }
    $path = $PlayniteApi.Database.GetFullFilePath($file)
    if ([IO.File]::Exists($path)) { $path } else { $null }
}

function Get-CaddyReleaseDate($date) {
    if ($null -eq $date) { return $null }
    if ($date.Day) { return '{0:0000}-{1:00}-{2:00}' -f $date.Year, $date.Month, $date.Day }
    if ($date.Month) { return '{0:0000}-{1:00}' -f $date.Year, $date.Month }
    '{0:0000}' -f $date.Year
}

# --- every way to start a game -------------------------------------------------------------------------
# Playnite's own list and order (GetPlayActions in its GamesEditor), because a start link names a way
# by its place in that list. First what the library and other add-ons offer, then the game's own play
# actions, where one emulator action can stand for several profiles and ROM files.

function Add-CaddyWay($ways, $kind, $name, $launcher) {
    $key = "$kind/$name"
    $same = @($ways | Where-Object { $_.key -ceq $key -or $_.key -clike ([WildcardPattern]::Escape($key) + '#*') }).Count
    if ($same) { $key = "$key#$($same + 1)" }
    [void]$ways.Add([ordered]@{ key = $key; name = $name; launcher = $launcher; kind = $kind; index = $ways.Count })
}

function Get-CaddyProfiles($game, $emulator) {
    $mine = @($game.PlatformIds)
    foreach ($custom in $emulator.CustomProfiles) {
        if (@($custom.Platforms | Where-Object { $mine -contains $_ }).Count) { $custom }
    }
    $built = $null
    if ($emulator.BuiltInConfigId) { $built = $PlayniteApi.Emulation.GetEmulator($emulator.BuiltInConfigId) }
    if (-not $built) { return }
    foreach ($known in $emulator.BuiltinProfiles) {
        $definition = $built.Profiles | Where-Object { $_.Name -ceq $known.BuiltInProfileName } | Select-Object -First 1
        if ($definition -and @($game.Platforms | Where-Object { $_.SpecificationId -and $definition.Platforms -ccontains $_.SpecificationId }).Count) { $known }
    }
}

function Add-CaddyEmulatorWay($ways, $game, $name, $emulator) {
    $roms = @($game.Roms | Where-Object { $_ })
    if ($roms.Count -le 1) { Add-CaddyWay $ways 'emulator' $name $emulator.Name; return }
    foreach ($rom in $roms) { Add-CaddyWay $ways 'emulator' "${name}: $($rom.Name)" $emulator.Name }
}

function Add-CaddyWays($ways, $game) {
    foreach ($plugin in $PlayniteApi.Addons.Plugins) {
        $own = $plugin.Id -eq $game.PluginId
        if ($own -and -not $game.IncludeLibraryPluginAction) { continue }
        try {
            $ask = New-Object Playnite.SDK.Plugins.GetPlayActionsArgs
            $ask.Game = $game
            foreach ($controller in @($plugin.GetPlayActions($ask))) {
                if (-not $controller) { continue }
                $launcher = $null
                if ($plugin -is [Playnite.SDK.Plugins.LibraryPlugin]) { $launcher = [string]$plugin.Name }
                if ($own) { $kind = 'library' } else { $kind = 'addon' }
                Add-CaddyWay $ways $kind ([string]$controller.Name) $launcher
                $controller.Dispose()
            }
        }
        catch { $__logger.Warn("Caddy: no play actions from $($plugin.GetType().Name) for $($game.Name): $_") }
    }
    $any = $false
    foreach ($action in $game.GameActions) {
        if (-not $action.IsPlayAction) { continue }
        if ([string]$action.Type -ne 'Emulator') {
            Add-CaddyWay $ways ([string]$action.Type).ToLowerInvariant() ([string]$action.Name) $null
        }
        elseif ($action.EmulatorId -eq [Guid]::Empty) {               # "choose on startup": every emulator that fits
            if ($any) { continue }
            foreach ($emulator in @($PlayniteApi.Database.Emulators | Sort-Object -CaseSensitive -Property Name)) {
                $profiles = @(Get-CaddyProfiles $game $emulator | Sort-Object -CaseSensitive -Property Name)
                foreach ($profile_ in $profiles) {
                    $any = $true
                    $name = [string]$emulator.Name
                    if ($profiles.Count -gt 1) { $name = "${name}: $($profile_.Name)" }
                    Add-CaddyEmulatorWay $ways $game $name $emulator
                }
            }
        }
        else {
            $emulator = $PlayniteApi.Database.Emulators.Get($action.EmulatorId)
            if (-not $emulator) { continue }
            if ($null -eq $action.EmulatorProfileId) {
                foreach ($profile_ in @(Get-CaddyProfiles $game $emulator)) { Add-CaddyEmulatorWay $ways $game "$($action.Name): $($profile_.Name)" $emulator }
            }
            elseif (@($emulator.AllProfiles | Where-Object { $_.Id -ceq $action.EmulatorProfileId }).Count) {
                Add-CaddyEmulatorWay $ways $game ([string]$action.Name) $emulator
            }
        }
    }
}

function Get-CaddyGame($game) {
    # Arrays go into the table straight from .NET: what a function returns can turn into
    # {"value": [...], "Count": n} in the JSON of Windows PowerShell 5.1.
    $ways = New-Object System.Collections.ArrayList
    if ($game.IsInstalled) { Add-CaddyWays $ways $game }              # Playnite installs the others first
    $links = New-Object System.Collections.ArrayList
    foreach ($link in $game.Links) { if ($link -and $link.Url) { [void]$links.Add([ordered]@{ name = $link.Name; url = $link.Url }) } }
    $actions = New-Object System.Collections.ArrayList
    foreach ($action in $game.GameActions) { if ($action -and -not $action.IsPlayAction) { [void]$actions.Add([string]$action.Name) } }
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
        library     = $script:Libraries[$game.PluginId.ToString()]
        source      = $source
        year        = $game.ReleaseYear
        installed   = $game.IsInstalled
        hidden      = $game.Hidden
        favorite    = $game.Favorite
        added       = ConvertTo-UnixTime $game.Added
        played      = ConvertTo-UnixTime $game.LastActivity
        playtime    = $game.Playtime
        status      = $status
        platforms   = [string[]](Get-Names $game.Platforms)
        genres      = [string[]](Get-Names $game.Genres)
        developers  = [string[]](Get-Names $game.Developers)
        publishers  = [string[]](Get-Names $game.Publishers)
        series      = [string[]](Get-Names $game.Series)
        categories  = [string[]](Get-Names $game.Categories)
        tags        = [string[]](Get-Names $game.Tags)
        features    = [string[]](Get-Names $game.Features)
        user_score  = $game.UserScore
        critic_score = $game.CriticScore
        description = $game.Description
        cover       = Get-CaddyPicture $game.CoverImage
        roms        = $roms
        launch      = $ways.ToArray()
        actions     = $actions.ToArray()
        links       = $links.ToArray()
        release     = Get-CaddyReleaseDate $game.ReleaseDate
        modified    = ConvertTo-UnixTime $game.Modified
        play_count  = $game.PlayCount
        size        = $game.InstallSize
        folder      = $game.InstallDirectory
        version     = $game.Version
        community_score = $game.CommunityScore
        age_ratings = [string[]](Get-Names $game.AgeRatings)
        regions     = [string[]](Get-Names $game.Regions)
        notes       = $game.Notes
        manual      = $game.Manual
        hdr         = $game.EnableSystemHdr
        background  = Get-CaddyPicture $game.BackgroundImage
        icon        = Get-CaddyPicture $game.Icon
    }
}

$script:Libraries = @{}                                               # store id -> its name in Playnite

# now.json: which library.json is the newest, and what the last started game is doing.
$script:Now = [ordered]@{ library = 0; id = $null; name = $null; status = $null; at = 0; seconds = 0; process = 0; folder = $null }

function Write-CaddyNow { Write-CaddyText 'now.json' (ConvertTo-CaddyJson $script:Now) }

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
    $script:Libraries = @{}
    foreach ($plugin in $PlayniteApi.Addons.Plugins) {
        if ($plugin -is [Playnite.SDK.Plugins.LibraryPlugin]) { $script:Libraries[$plugin.Id.ToString()] = [string]$plugin.Name }
    }
    # One title at a time, so that no library is too long for ConvertTo-Json.
    $games = New-Object System.Collections.ArrayList
    $ways = New-Object System.Collections.ArrayList
    foreach ($game in $PlayniteApi.Database.Games) {
        $one = Get-CaddyGame $game
        [void]$games.Add((ConvertTo-CaddyJson $one))
        if ($one.launch.Count) { [void]$ways.Add('"' + $one.id + '":' + (ConvertTo-CaddyJson $one.launch)) }
    }
    Write-CaddyText 'ways.json' ('{' + ($ways -join ',') + '}')
    Write-CaddyText 'library.json' ('{"version":2,"games":[' + ($games -join ',') + ']}')
    $script:Now.library = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    Write-CaddyNow
    $__logger.Info("Caddy: wrote $($games.Count) games")
}

# --- recompiled games ----------------------------------------------------------------------------------
# recomps.ps1 says what their launchers have installed. This keeps Playnite's entries in step.

. (Join-Path $PSScriptRoot 'recomps.ps1')

function Get-CaddyPlainName($name) { (([string]$name).ToLowerInvariant() -replace '[^\p{L}\p{Nd}]+', ' ').Trim() }

function Get-CaddyFolderName($folder) { ([string]$folder).Replace('/', '\').TrimEnd('\').ToLowerInvariant() }

function Test-CaddyPc($game) {
    foreach ($platform in $game.Platforms) { if ($platform -and $platform.SpecificationId -ne 'pc_windows' -and $platform.Name -notmatch '^PC') { return $false } }
    $true
}

# The entry a recompiled game has already: made here, by hand, or by a plugin of its launcher.
function Find-CaddyRecomp($recomp) {
    $named = @()
    foreach ($game in $PlayniteApi.Database.Games) {
        if ($game.GameId -ceq $recomp.key -and $game.PluginId -eq [Guid]::Empty) { return $game }
        if ($game.PluginId -ne [Guid]::Empty -and [string]$game.Source.Name -notmatch 'Recomp|Quiver') { continue }
        if (-not (Test-CaddyPc $game)) { continue }
        $same = (Get-CaddyPlainName $game.Name) -eq (Get-CaddyPlainName $recomp.name)
        # Several games of one recomp share its folder, so there the name has to fit as well.
        $place = $recomp.folder -and (Get-CaddyFolderName $game.InstallDirectory) -eq (Get-CaddyFolderName $recomp.folder)
        if ($place -and ($same -or $recomp.key -notlike '*--*')) { return $game }
        if ($same) { $named += $game }
    }
    if ($named.Count -eq 1) { $named[0] }
}

function New-CaddyRecomp($recomp) {
    $game = New-Object Playnite.SDK.Models.Game $recomp.name
    $game.GameId = $recomp.key
    $game.Added = Get-Date
    $game.SourceId = $PlayniteApi.Database.Sources.Add($recomp.launcher).Id
    $pc = $PlayniteApi.Database.Platforms | Where-Object { $_.SpecificationId -eq 'pc_windows' } | Select-Object -First 1
    if (-not $pc) { $pc = $PlayniteApi.Database.Platforms.Add('PC (Windows)') }
    $game.PlatformIds = [Collections.Generic.List[Guid]]@($pc.Id)
    if ($recomp.cover) { try { $game.CoverImage = $PlayniteApi.Database.AddFile($recomp.cover, $game.Id) } catch { } }
    [void]$PlayniteApi.Database.Games.Add($game)
    $PlayniteApi.Database.Games.Get($game.Id)
}

function Set-CaddyWay($action, $way) {
    $action.Path = $way.program
    $action.Arguments = $way.arguments
    $action.WorkingDir = $way.folder
    if ($way.follow) { $action.TrackingMode = 'Directory'; $action.TrackingPath = $way.follow }
}

# A launcher and what the entry got from it last time. Only what differs from that is written, so
# whatever was changed or taken out in Playnite stays that way.
function Update-CaddyRecomp($game, $recomp, $last) {
    $changed = $false
    if (-not $game.IsInstalled) { $game.IsInstalled = $true; $changed = $true }
    if ($recomp.folder -and $game.InstallDirectory -ne $recomp.folder -and (-not $game.InstallDirectory -or $game.InstallDirectory -eq $last.folder)) {
        $game.InstallDirectory = $recomp.folder; $changed = $true
    }
    if ($recomp.version -and $game.Version -ne $recomp.version -and (-not $game.Version -or $game.Version -eq $last.version)) {
        $game.Version = $recomp.version; $changed = $true
    }
    if ($recomp.seconds -gt [long]$last.seconds -and $recomp.seconds -gt $game.Playtime) { $game.Playtime = [uint64]$recomp.seconds; $changed = $true }
    if ($recomp.played -and (-not $game.LastActivity -or $game.LastActivity -lt $recomp.played)) { $game.LastActivity = $recomp.played; $changed = $true }
    if ($null -eq $game.GameActions) { $game.GameActions = New-Object 'System.Collections.ObjectModel.ObservableCollection[Playnite.SDK.Models.GameAction]' }
    foreach ($way in $recomp.ways) {
        $before = $last.ways | Where-Object { $_.name -eq $way.name } | Select-Object -First 1
        if ($before -and $before.program -eq $way.program -and $before.arguments -eq $way.arguments) { continue }
        $there = $game.GameActions | Where-Object { $_.Path -eq $way.program -and [string]$_.Arguments -eq $way.arguments } | Select-Object -First 1
        if ($there) { continue }
        if ($before) {
            $there = $game.GameActions | Where-Object { $_.Path -eq $before.program -and [string]$_.Arguments -eq [string]$before.arguments } | Select-Object -First 1
            if ($there) { Set-CaddyWay $there $way; $changed = $true }
            continue                                                  # otherwise it was taken out in Playnite
        }
        $action = New-Object Playnite.SDK.Models.GameAction
        $action.Type = 'File'
        $action.IsPlayAction = $true
        $action.Name = $way.name
        Set-CaddyWay $action $way
        $game.GameActions.Add($action)
        $changed = $true
    }
    $changed
}

# Gone from its launcher. True when the entry has changed.
function Remove-CaddyRecomp($game, $last) {
    $mine = @($game.GameActions | Where-Object {
            $action = $_
            @($last.ways | Where-Object { $_.program -eq $action.Path -and [string]$_.arguments -eq [string]$action.Arguments }).Count })
    $others = @($game.GameActions | Where-Object { $_.IsPlayAction -and $mine -notcontains $_ })
    if (-not $others.Count) {
        if (-not $game.IsInstalled) { return $false }
        $game.IsInstalled = $false
        return $true
    }
    foreach ($action in $mine) { [void]$game.GameActions.Remove($action) }
    $mine.Count -gt 0
}

function Sync-CaddyRecomps {
    $found = Get-Recomps
    $file = Join-Path (Get-CaddyFolder) 'recomps.json'
    $last = @{}
    if ([IO.File]::Exists($file)) {
        foreach ($property in ([IO.File]::ReadAllText($file) | ConvertFrom-Json).PSObject.Properties) { $last[$property.Name] = $property.Value }
    }
    $games = $PlayniteApi.Database.Games
    # None of the entries is left: another library, not a clean-up.
    if ($last.Count -and -not @($last.Values | Where-Object { $games.ContainsItem([Guid]$_.entry) }).Count) { $last = @{} }
    $next = [ordered]@{}
    $new = 0
    foreach ($launcher in $found.Keys) {
        foreach ($recomp in $found[$launcher]) {
            if (-not $recomp.ways.Count) { continue }
            $before = $last[$recomp.key]
            $game = $null
            if ($before) {
                if (-not $games.ContainsItem([Guid]$before.entry)) { $next[$recomp.key] = $before; continue }    # deleted in Playnite
                $game = $games.Get([Guid]$before.entry)
            }
            else { $game = Find-CaddyRecomp $recomp }
            if (-not $game) { $game = New-CaddyRecomp $recomp; $new++ }
            # An entry of the launcher's own Playnite plugin is that plugin's to look after.
            if ($game.PluginId -eq [Guid]::Empty -and (Update-CaddyRecomp $game $recomp $before)) { $games.Update($game) }
            $next[$recomp.key] = [ordered]@{ entry = $game.Id.ToString(); folder = $recomp.folder; version = $recomp.version; seconds = $recomp.seconds; ways = $recomp.ways.ToArray(); gone = $false }
        }
    }
    foreach ($key in $last.Keys) {
        if ($next.Contains($key)) { continue }
        $before = $last[$key]
        $next[$key] = $before
        if ($before.gone -or -not $found.Contains($key.Split('/')[0]) -or -not $games.ContainsItem([Guid]$before.entry)) { continue }
        $game = $games.Get([Guid]$before.entry)
        if ($game.PluginId -eq [Guid]::Empty -and (Remove-CaddyRecomp $game $before)) { $games.Update($game) }
        # With other ways left its own were taken out, so after a new install they are added again.
        if ($game.IsInstalled) { $before.ways = @() }
        $before.gone = $true
    }
    if ($next.Count) { Write-CaddyText 'recomps.json' (ConvertTo-CaddyJson $next) }
    if ($new) { $__logger.Info("Caddy: $new recompiled games are new") }
}

function Update-Caddy {
    try { Sync-CaddyRecomps } catch { $__logger.Error("Caddy: recompiled games: $_") }       # the library goes out all the same
    Send-CaddyLibrary
}

function OnApplicationStarted { Update-Caddy }
function OnLibraryUpdated { Update-Caddy }
function OnGameInstalled { param($evnArgs) Send-CaddyLibrary }
function OnGameUninstalled { param($evnArgs) Send-CaddyLibrary }

# Playnite's list may have been edited since it was written out, and then the same place in it is
# another way to start. Better none than the wrong one: the list is sent again, and the stream ends.
function OnGameStarting {
    param($evnArgs)
    Set-CaddyStatus $evnArgs.Game 'starting' 0 0
    $asked = $null
    try { $asked = [IO.File]::ReadAllText((Join-Path (Get-CaddyFolder) 'session.json')) | ConvertFrom-Json } catch { }
    if (-not $asked -or -not $asked.kind -or $asked.id -ne $evnArgs.Game.Id.ToString()) { return }
    if ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() - $asked.since -gt 180000) { return }
    $action = $evnArgs.SourceAction                                   # nothing for the library's own way
    if ($asked.kind -in 'library', 'addon') { $right = $null -eq $action }
    else { $right = $action -and [string]$action.Name -ceq [string]$asked.option_name }
    if ($right) { return }
    $evnArgs.CancelStartup = $true
    $__logger.Warn("Caddy: the ways to start $($evnArgs.Game.Name) have changed, not started")
    Send-CaddyLibrary
}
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
    $item.Description = 'Import recompiled games and send the library'
    $item.FunctionName = 'Update-CaddyFromMenu'
    $item.MenuSection = '@Caddy'
    $item
}
function Update-CaddyFromMenu { param($menuArgs) Update-Caddy }
