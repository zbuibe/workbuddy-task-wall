# WorkBuddy 多机监控 · 远端上报器（PowerShell 版，Windows 自带，无需 Python）
# 只读本机 ~/.workbuddy 落盘文件，把任务摘要 POST 到中央监控墙。
# 用法：
#   powershell -ExecutionPolicy Bypass -File reporter.ps1 -Hub http://<中央墙IP>:8765 -Label 4090
param(
  [Parameter(Mandatory=$true)][string]$Hub,
  [string]$Label = $env:COMPUTERNAME,
  [string]$WbHome = "$env:USERPROFILE\.workbuddy",
  [double]$Interval = 2
)

$ActiveStates = @('working','pending')
$StateLabel = @{ working='进行中'; pending='待处理'; idle='空闲'; completed='已完成'; failed='失败'; planning='规划中' }
$EventLimit = 24; $TailKB = 384; $HotSeconds = 120

function Get-MsgText($c) {
  if ($c -is [string]) { return $c }
  if ($c -is [array]) {
    return (($c | ForEach-Object {
      if ($_ -is [string]) { $_ }
      elseif ($_.text) { $_.text }
      elseif ($_.content) { $_.content }
    }) -join "`n")
  }
  if ($c.text) { return $c.text }
  if ($c.content) { return $c.content }
  return ''
}

function Read-TailEvents($path) {
  $evs = @()
  if (-not (Test-Path $path)) { return $evs }
  try {
    $size = (Get-Item $path).Length
    $tail = [Math]::Min($size, $TailKB * 1024)
    $fs = [System.IO.File]::OpenRead($path)
    $fs.Seek($size - $tail, 'Begin') | Out-Null
    $sr = New-Object System.IO.StreamReader($fs)
    $raw = $sr.ReadToEnd(); $sr.Close(); $fs.Close()
    $lines = $raw -split "`n"
    if ($tail -lt $size) { $lines = $lines | Select-Object -Skip 1 }
    foreach ($line in $lines) {
      $line = $line.Trim()
      if (-not $line) { continue }
      try { $o = $line | ConvertFrom-Json } catch { continue }
      $ts = $null; if ($o.timestamp) { $ts = $o.timestamp }
      if ($o.type -eq 'message') {
        $t = (Get-MsgText $o.content).Trim()
        if ($t) { $evs += @{ kind='message'; role="$($o.role)"; text=$t; ts=$ts } }
      } elseif ($o.type -eq 'function_call') {
        $evs += @{ kind='tool'; role='tool'; text="$($o.name)"; ts=$ts }
      } elseif ($o.type -eq 'reasoning') {
        $t = (Get-MsgText $o.content).Trim()
        if ($t) { $evs += @{ kind='thinking'; role='thinking'; text=$t; ts=$ts } }
      }
    }
  } catch {}
  return $evs | Select-Object -Last $EventLimit
}

function Collect {
  $snapFile = Get-ChildItem -Path (Join-Path $WbHome '*\sidebar-list-snapshot.json') -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
  $items = @()
  if ($snapFile) {
    try { $items = @((Get-Content $snapFile.FullName -Raw -Encoding UTF8 | ConvertFrom-Json).items) } catch {}
  }
  $index = @{}
  Get-ChildItem -Path (Join-Path $WbHome 'projects') -Recurse -Filter *.jsonl -ErrorAction SilentlyContinue | ForEach-Object {
    if (-not $index.ContainsKey($_.BaseName)) { $index[$_.BaseName] = $_.FullName }
  }
  $now = [DateTimeOffset]::Now.ToUnixTimeSeconds()
  $hot = @{}
  Get-ChildItem -Path (Join-Path $WbHome 'projects') -Directory -ErrorAction SilentlyContinue | ForEach-Object {
    Get-ChildItem -Path $_.FullName -Filter *.jsonl -ErrorAction SilentlyContinue | ForEach-Object {
      $mt = [int][double]::Parse((Get-Date $_.LastWriteTime -UFormat %s))
      if ($now - $mt -le $HotSeconds) { $hot[$_.BaseName] = $mt }
    }
  }
  $tasks = @(); $added = @{}
  foreach ($it in $items) {
    $st = "$($it.state)"
    if ($ActiveStates -notcontains $st) { continue }
    $cid = "$($it.id)"
    $la = 0; if ($it.lastActivityAt) { $la = [long]$it.lastActivityAt }
    $tasks += @{ id=$cid; title=if($it.title){$it.title}else{'(未命名任务)'}; state=$st;
      stateLabel=$StateLabel[$st]; lastActivityAt=''; activityAt=$la;
      workspace=if($it.space -and $it.space.name){$it.space.name}else{''};
      events=@(Read-TailEvents $index[$cid]) }
    $added[$cid] = $true
  }
  foreach ($cid in $hot.Keys) {
    if ($added.ContainsKey($cid)) { continue }
    $it = $items | Where-Object { "$($_.id)" -eq $cid } | Select-Object -First 1
    $tasks += @{ id=$cid; title=if($it -and $it.title){$it.title}else{'(未命名任务)'}; state='working';
      stateLabel='进行中'; lastActivityAt=''; activityAt=[long]($hot[$cid]*1000);
      workspace=if($it -and $it.space -and $it.space.name){$it.space.name}else{''};
      events=@(Read-TailEvents $index[$cid]) }
  }
  $tasks = $tasks | Sort-Object @{Expression={ if ($_.state -ne 'working') {1}else{0} }}, @{Expression={-$_.activityAt}}
  $recent = @()
  foreach ($it in ($items | Sort-Object { if ($_.lastActivityAt) {[long]$_.lastActivityAt} else {0} } -Descending | Select-Object -First 16)) {
    $st = "$($it.state)"; $cid = "$($it.id)"
    $la = 0; if ($it.lastActivityAt) { $la = [long]$it.lastActivityAt }
    $recent += @{ id=$cid; title=if($it.title){$it.title}else{'(未命名任务)'}; state=$st;
      stateLabel=$StateLabel[$st]; active=($ActiveStates -contains $st -or $added.ContainsKey($cid));
      lastActivityAt=''; lastActivityMs=$la }
  }
  return @{ tasks=$tasks; recent=$recent }
}

Write-Host "reporter(ps1) 启动：label=$Label hub=$Hub wb=$WbHome"
while ($true) {
  try {
    $data = Collect
    $payload = @{ machine=$Label } + $data
    $json = $payload | ConvertTo-Json -Depth 8 -Compress
    Invoke-RestMethod -Method Post -Uri "$Hub/api/report" -Body ([System.Text.Encoding]::UTF8.GetBytes($json)) -ContentType 'application/json; charset=utf-8' -TimeoutSec 5 | Out-Null
  } catch {
    Write-Host ("上报失败（稍后重试）: " + $_.Exception.Message)
  }
  if ($env:TWB_ONE_SHOT) { break }
  Start-Sleep -Seconds $Interval
}