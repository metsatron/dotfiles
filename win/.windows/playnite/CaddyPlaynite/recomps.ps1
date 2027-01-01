# The games that RecompLauncher, Quiver and RecompHub have installed. Reads their lists, writes nothing.

function Read-RecompList($path) {
    if (-not [IO.File]::Exists($path)) { return $null }
    [IO.File]::ReadAllText($path) | ConvertFrom-Json                  # a broken list is the caller's problem
}

# Only such an id may stand on a command line: one like "--quit" would be a command.
function Test-RecompId($id) { [string]$id -cmatch '^[A-Za-z0-9_.][A-Za-z0-9_.-]*$' }

function Get-RecompProgram($name, $file) {
    $list = 'Software\Microsoft\Windows\CurrentVersion\Uninstall'
    foreach ($key in "HKCU:\$list\$name", "HKLM:\$list\$name") {
        $entry = Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue
        if (-not $entry) { continue }
        if ($entry.InstallLocation) {
            $path = Join-Path ([string]$entry.InstallLocation).Trim('"') $file
            if ([IO.File]::Exists($path)) { return $path }
        }
        if ($entry.DisplayIcon) {
            $path = ([string]$entry.DisplayIcon -replace ',-?\d+$', '').Trim('"')
            if ([IO.File]::Exists($path) -and [IO.Path]::GetFileName($path) -eq $file) { return $path }
        }
    }
    $path = [IO.Path]::Combine([string]$env:LOCALAPPDATA, $name, $file)
    if ([IO.File]::Exists($path)) { $path } else { $null }
}

# follow: the launcher may hand the game over and leave, so its folder is watched instead.
function New-RecompWay($name, $program, $arguments, $folder, $follow) {
    [pscustomobject]@{ name = $name; program = $program; arguments = $arguments; folder = $folder; follow = $follow }
}

function New-Recomp($launcher, $id, $name, $folder) {
    [pscustomobject]@{
        key = "$launcher/$id"; launcher = $launcher; name = [string]$name; folder = $folder
        version = $null; seconds = 0; played = $null; cover = $null; ways = (New-Object System.Collections.ArrayList)
    }
}

function Get-RecompPath($folder, $file) {
    if ($folder -and $file) { [IO.Path]::Combine($folder, ([string]$file).Replace('/', [IO.Path]::DirectorySeparatorChar)) }
}

function Get-RecompLauncherGames($data) {
    $library = Read-RecompList (Join-Path $data 'library.json')
    if (-not $library -or -not $library.installed) { return }
    $catalog = $null
    try { $catalog = Read-RecompList ([IO.Path]::Combine($data, 'cache', 'pc-catalog.json')) } catch { }
    $program = Get-RecompProgram 'RecompLauncher' 'recomplauncher.exe'
    foreach ($property in $library.installed.PSObject.Properties) {
        $id, $app = $property.Name, $property.Value
        if (-not (Test-RecompId $id) -or -not $app.path) { continue }
        $known = $catalog.apps | Where-Object { $_.id -ceq $id } | Select-Object -First 1
        # One recomp can hold several games, each with an id of its own.
        $parts = @()
        foreach ($list in $app.release_file.games, $known.games) {
            if (-not $parts.Count) { $parts = @($list | Where-Object { $_.name -and (Test-RecompId $_.id) }) }
            if ($parts.Count -lt 2) { $parts = @() }
        }
        $wanted = @(foreach ($part in $parts) { [pscustomobject]@{ id = "$id--$($part.id)"; name = $part.name } })
        if (-not $wanted.Count) {
            $name = $app.name
            if (-not $name) { $name = $id }
            $wanted = @([pscustomobject]@{ id = $id; name = $name })
        }
        foreach ($one in $wanted) {
            $game = New-Recomp 'RecompLauncher' $one.id $one.name $app.path
            $game.version = $app.tag
            if ($known.cover -match '^https?://') { $game.cover = $known.cover }
            if ($wanted.Count -eq 1) {
                $game.seconds = [long]$app.played_secs
                if ($app.last_played) { $game.played = [DateTimeOffset]::FromUnixTimeSeconds([long]$app.last_played).LocalDateTime }
            }
            if ($program) { [void]$game.ways.Add((New-RecompWay 'RecompLauncher' $program "--play $($one.id)" ([IO.Path]::GetDirectoryName($program)) $app.path)) }
            $exe = Get-RecompPath $app.path $app.exe
            if ($exe -and $wanted.Count -eq 1) { [void]$game.ways.Add((New-RecompWay 'Without launcher' $exe ([string]$app.args) $app.path $null)) }
            $game
        }
    }
}

function Get-QuiverGames($data) {
    $installs = Read-RecompList (Join-Path $data 'installs.json')
    if (-not $installs) { return }
    $names = @{}
    foreach ($app in (Read-RecompList (Join-Path $data 'library.json'))) { if ($app.id) { $names[[string]$app.id] = $app.name } }
    $program = Get-RecompProgram 'Quiver Launcher' 'quiver-launcher.exe'
    foreach ($property in $installs.PSObject.Properties) {
        $id, $app = $property.Name, $property.Value
        if (-not (Test-RecompId $id)) { continue }
        $name = @($names[$id], $app.folder, $id | Where-Object { $_ })[0]
        $game = New-Recomp 'Quiver' $id $name $app.dir                # no dir: it is in Quiver's usual folder
        $game.version = $app.version
        $game.seconds = [long]$app.playTime
        if ($app.lastPlayed) { $game.played = [DateTimeOffset]::FromUnixTimeMilliseconds([long]$app.lastPlayed).LocalDateTime }
        if ($program) { [void]$game.ways.Add((New-RecompWay 'Quiver' $program "--launch $id" ([IO.Path]::GetDirectoryName($program)) $null)) }
        $exe = Get-RecompPath $app.dir @($app.executables)[0]
        if ($exe) { [void]$game.ways.Add((New-RecompWay 'Without launcher' $exe '' $app.dir $null)) }
        $game
    }
}

function Get-RecompHubGames($data) {
    $installed = Read-RecompList (Join-Path $data 'installed.json')
    if (-not $installed -or -not $installed.apps) { return }
    foreach ($property in $installed.apps.PSObject.Properties) {
        $id, $app = $property.Name, $property.Value
        $exe = Get-RecompPath $app.dir $app.exe
        if (-not $exe) { continue }
        $name = $app.name
        if (-not $name) { $name = $id }
        $game = New-Recomp 'RecompHub' $id $name $app.dir
        $game.version = $app.version
        [void]$game.ways.Add((New-RecompWay 'Play' $exe '' $app.dir $null))
        $game
    }
}

# Each launcher with its games. One whose list cannot be read is left out, so nothing counts as uninstalled.
function Get-Recomps {
    $quiver = $env:QUIVER_DATA
    if (-not $quiver) { $quiver = Join-Path $env:APPDATA 'com.quiverlauncher.app' }
    $found = [ordered]@{}
    try { $found['RecompLauncher'] = @(Get-RecompLauncherGames (Join-Path $env:APPDATA 'com.recomplauncher.app')) } catch { Write-Warning "RecompLauncher: $_" }
    try { $found['Quiver'] = @(Get-QuiverGames $quiver) } catch { Write-Warning "Quiver: $_" }
    try { $found['RecompHub'] = @(Get-RecompHubGames (Join-Path $env:LOCALAPPDATA 'RecompHub')) } catch { Write-Warning "RecompHub: $_" }
    $found
}
