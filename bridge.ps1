# Connects media-agent to MCP clients that only start local programs: the server itself speaks HTTP.
# Runs on the PowerShell built into Windows. The access key comes from the environment variable MCP_TOKEN.
param([string]$Url)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Net.Http
$utf8 = New-Object Text.UTF8Encoding $false
$in = New-Object IO.StreamReader ([Console]::OpenStandardInput()), $utf8
$writer = New-Object IO.StreamWriter ([Console]::OpenStandardOutput()), $utf8
$writer.AutoFlush = $true
# Answers come at the same time, and a line must not break another one.
$out = [IO.TextWriter]::Synchronized($writer)
# Windows allows two connections to one address by default.
[Net.ServicePointManager]::DefaultConnectionLimit = 8
# A redirect would mean a wrong address, and the key must not follow it.
$handler = New-Object Net.Http.HttpClientHandler
$handler.AllowAutoRedirect = $false
$http = New-Object Net.Http.HttpClient $handler
$http.Timeout = [TimeSpan]::FromMinutes(5)
$state = [hashtable]::Synchronized(@{ version = $null })

$send = {
    param($line, $Url, $http, $out, $state, $key)
    $ErrorActionPreference = 'Stop'
    $utf8 = New-Object Text.UTF8Encoding $false
    $id = $null
    try {
        $id = ($line | ConvertFrom-Json).id
        $req = New-Object Net.Http.HttpRequestMessage ([Net.Http.HttpMethod]::Post), $Url
        $req.Content = New-Object Net.Http.StringContent $line, $utf8, 'application/json'
        [void]$req.Headers.TryAddWithoutValidation('Accept', 'application/json, text/event-stream')
        [void]$req.Headers.TryAddWithoutValidation('Authorization', "Bearer $key")
        if ($state.version) { [void]$req.Headers.TryAddWithoutValidation('MCP-Protocol-Version', $state.version) }
        $res = $http.SendAsync($req, [Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
        [void]$res.EnsureSuccessStatusCode()
        $body = New-Object IO.StreamReader ($res.Content.ReadAsStreamAsync().GetAwaiter().GetResult()), $utf8
        $sse = "$($res.Content.Headers.ContentType)" -like 'text/event-stream*'
        while ($true) {
            # The limit of HttpClient ends with the headers, so a line has one of its own.
            $next = $body.ReadLineAsync()
            if (-not $next.Wait(300000)) { $res.Dispose(); throw 'media-agent stopped answering' }
            $part = $next.Result
            if ($null -eq $part) { break }
            if ($sse) { if ($part -notlike 'data:*') { continue }; $part = $part.Substring(5).Trim() }
            if (-not $part) { continue }
            if (-not $state.version -and $part -match '"protocolVersion"\s*:\s*"([^"]+)"') { $state.version = $Matches[1] }
            $out.WriteLine($part)
        }
    } catch {
        $reason = $_.Exception.GetBaseException().Message
        [Console]::Error.WriteLine($reason)
        if ($null -ne $id) { $out.WriteLine((@{jsonrpc='2.0'; id=$id; error=@{code=-32000; message=$reason}} | ConvertTo-Json -Compress)) }
    }
}

$pool = [RunspaceFactory]::CreateRunspacePool(1, 8)
$pool.Open()
$running = New-Object Collections.ArrayList
while ($null -ne ($line = $in.ReadLine())) {
    if (-not $line.Trim()) { continue }
    $call = @($line, $Url, $http, $out, $state, $env:MCP_TOKEN)
    # The first answer tells the version of the protocol; everything after it goes side by side.
    if (-not $state.version) { & $send @call; continue }
    foreach ($done in @($running | Where-Object { $_.wait.IsCompleted })) { $done.shell.Dispose(); $running.Remove($done) }
    $shell = [PowerShell]::Create()
    $shell.RunspacePool = $pool
    [void]$shell.AddScript($send.ToString())
    foreach ($value in $call) { [void]$shell.AddArgument($value) }
    [void]$running.Add(@{ shell = $shell; wait = $shell.BeginInvoke() })
}
foreach ($left in @($running)) { try { [void]$left.shell.EndInvoke($left.wait) } catch { } }
