<#
.SYNOPSIS
  Summarises one larp session's play.log for A/B performance tests.

.DESCRIPTION
  Reads the per-five-second frame lines ("N fps, M ms/frame (P ms preparing ...),
  D draws/frame") and keeps the in-world ones (at least -MinDraws draws a frame;
  menus and loading screens draw a few hundred at most). Prints the fps spread,
  the submission preparing time and the draw count, how long the start held the
  title for pipelines, and the switches the run said it had on. With -Csv the
  row is appended to a file, so several sessions with different settings can be
  compared side by side.

.EXAMPLE
  .\session-report.ps1 -Log D:\games\CNF-Larp-AMD\logs\play.log -Label sleepcap-on -Csv D:\perf-runs.csv
#>
param(
    [string]$Log = 'D:\games\CNF-Larp-AMD\logs\play.log',
    [string]$Label = '',
    [string]$Csv = '',
    [int]$MinDraws = 1000
)

$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $Log)) { throw "no log at $Log" }

$ansi = [regex]'\x1b\[[0-9;]*m'
$frameRx = [regex]'^(?<t>\S+)\s+INFO larp_gpu::host: (?<fps>[0-9.]+) fps, (?<ms>[0-9.]+) ms/frame \((?<prep>[0-9.]+) ms preparing.*?; (?<gpu>[0-9.]+) ms on the GPU.*?\), (?<draws>\d+) draws/frame; dropped per frame: (?<dropped>\d+) without a host pipeline \((?<making>\d+) being made\)'
$switchRx = [regex]'\((LARP_[A-Z0-9_]+)(=[^)]*)?\)|(LARP_[A-Z0-9_]+) is on|LARP_[A-Z0-9_]+=[^\s;,)]+'

$fgRx = [regex]'frame generation \S+ \d+x: per second (?<title>[0-9.]+) of the title.s frames, (?<shown>[0-9.]+) presented by it \((?<gen>[0-9.]+) generated'
$shown = New-Object System.Collections.Generic.List[double]
$frames = New-Object System.Collections.Generic.List[object]
$switches = New-Object 'System.Collections.Generic.SortedDictionary[string,string]'
$holdStart = $null; $holdEnd = $null; $first = $null; $last = $null; $build = ''

foreach ($raw in [System.IO.File]::ReadLines($Log)) {
    $line = $ansi.Replace($raw, '')
    if (-not $build -and $line.StartsWith('build ')) { $build = $line.Substring(5).Trim() }
    $m = $frameRx.Match($line)
    $g = $fgRx.Match($line)
    if ($g.Success -and [double]$g.Groups['gen'].Value -gt 1) { $shown.Add([double]$g.Groups['shown'].Value) }
    if ($m.Success) {
        $t = [datetime]::Parse($m.Groups['t'].Value, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AdjustToUniversal)
        if (-not $first) { $first = $t }
        $last = $t
        $making = [int]$m.Groups['making'].Value
        if ($making -gt 0 -and -not $holdStart) { $holdStart = $t }
        if ($holdStart -and -not $holdEnd -and $making -eq 0) { $holdEnd = $t }
        $frames.Add([pscustomobject]@{
            fps   = [double]$m.Groups['fps'].Value
            ms    = [double]$m.Groups['ms'].Value
            prep  = [double]$m.Groups['prep'].Value
            gpu   = [double]$m.Groups['gpu'].Value
            draws = [int]$m.Groups['draws'].Value
        })
        continue
    }
    if ($line -match ' INFO ' -and $line -match 'LARP_') {
        foreach ($s in $switchRx.Matches($line)) {
            if ($s.Groups[1].Success) {
                $name = $s.Groups[1].Value
                $value = if ($line -match '\bon=(true|false)') { $Matches[1] }
                    elseif ($s.Groups[2].Success) { $s.Groups[2].Value.TrimStart('=') }
                    elseif ($line -match '\bbudget_ms=(\d+)') { $Matches[1] }
                    else { 'said' }
            } elseif ($s.Groups[3].Success) {
                $name = $s.Groups[3].Value; $value = 'on'
            } else {
                $name = $s.Value.Split('=')[0]; $value = $s.Value.Substring($name.Length + 1)
            }
            if (-not $switches.ContainsKey($name)) { $switches[$name] = $value }
        }
    }
}

function Get-Pct([double[]]$sorted, [double]$p) {
    if ($sorted.Count -eq 0) { return [double]::NaN }
    $i = [math]::Min($sorted.Count - 1, [math]::Max(0, [int][math]::Floor($p * ($sorted.Count - 1))))
    return $sorted[$i]
}

$world = @($frames | Where-Object { $_.draws -ge $MinDraws })
$fps = [double[]]@($world | ForEach-Object { $_.fps } | Sort-Object)
$avg = { param($xs, $f) if ($xs.Count) { [math]::Round((($xs | Measure-Object -Property $f -Average).Average), 1) } else { [double]::NaN } }

$row = [pscustomobject]@{
    label            = $Label
    log_time         = (Get-Item -LiteralPath $Log).LastWriteTime.ToString('yyyy-MM-dd HH:mm')
    world_samples    = $world.Count
    world_minutes    = [math]::Round($world.Count * 5 / 60, 1)
    fps_median       = Get-Pct $fps 0.5
    fps_p10          = Get-Pct $fps 0.1
    fps_p90          = Get-Pct $fps 0.9
    fps_mean         = & $avg $world 'fps'
    frame_ms_mean    = & $avg $world 'ms'
    preparing_ms     = & $avg $world 'prep'
    gpu_wait_ms      = & $avg $world 'gpu'
    shown_fps_median = Get-Pct ([double[]]@($shown | Sort-Object)) 0.5
    draws_mean       = if ($world.Count) { [int](& $avg $world 'draws') } else { 0 }
    pipeline_hold_s  = if ($holdStart -and $holdEnd) { [int]($holdEnd - $holdStart).TotalSeconds } else { 0 }
    session_minutes  = if ($first) { [math]::Round(($last - $first).TotalMinutes, 1) } else { 0 }
    switches         = ($switches.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" }) -join ' '
}

"build     $build"
"log       $Log ($($row.log_time))"
"world     $($row.world_samples) samples of 5 s ($($row.world_minutes) min at >= $MinDraws draws/frame) of $($row.session_minutes) min"
"fps       median $($row.fps_median)  p10 $($row.fps_p10)  p90 $($row.fps_p90)  mean $($row.fps_mean)"
if ($shown.Count) { "shown     median $($row.shown_fps_median) fps on screen with frame generation ($($shown.Count) samples)" }
"frame     $($row.frame_ms_mean) ms: $($row.preparing_ms) ms preparing submissions, $($row.gpu_wait_ms) ms waiting on the GPU, $($row.draws_mean) draws"
"start     held $($row.pipeline_hold_s) s for pipelines"
"switches  $($row.switches)"

if ($Csv) {
    if (Test-Path -LiteralPath $Csv) {
        # A file written before a column was added: rewrite it with the column, empty for old rows.
        $old = @(Import-Csv -LiteralPath $Csv)
        $names = $row.PSObject.Properties.Name
        if ($old.Count -and ($names | Where-Object { $old[0].PSObject.Properties.Name -notcontains $_ })) {
            $old | Select-Object -Property $names | Export-Csv -LiteralPath $Csv -NoTypeInformation -Encoding UTF8
        }
    }
    $row | Export-Csv -LiteralPath $Csv -Append -NoTypeInformation -Encoding UTF8
    "appended to $Csv"
}
