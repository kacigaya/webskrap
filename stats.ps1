$prev = @{}
while ($true) {
  $now = @{}
  $top = Get-Process | ForEach-Object {
    $now[$_.Id] = $_.CPU
    if ($prev.ContainsKey($_.Id)) {
      [PSCustomObject]@{name=$_.Name; delta=$_.CPU-$prev[$_.Id]; pid=$_.Id}
    }
  } | Sort-Object delta -Descending | Select-Object -First 8
  "$(Get-Date -Format o) $([Environment]::TickCount64) $($top | ConvertTo-Json -Compress)" >> stats.txt
  $prev=$now
  Start-Sleep 2
}
