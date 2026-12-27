# Connects media-agent to MCP clients that only start local programs: the server itself speaks HTTP.
# Runs on the PowerShell built into Windows. The access key comes from the environment variable MCP_TOKEN.
param([string]$Url)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Net.Http
$utf8 = New-Object Text.UTF8Encoding $false
$in = New-Object IO.StreamReader ([Console]::OpenStandardInput()), $utf8
$out = New-Object IO.StreamWriter ([Console]::OpenStandardOutput()), $utf8
$out.AutoFlush = $true
$http = New-Object Net.Http.HttpClient
$http.Timeout = [TimeSpan]::FromMinutes(5)
$version = $null
while ($null -ne ($line = $in.ReadLine())) {
    if (-not $line.Trim()) { continue }
    $id = $null
    try {
        $id = ($line | ConvertFrom-Json).id
        $req = New-Object Net.Http.HttpRequestMessage ([Net.Http.HttpMethod]::Post), $Url
        $req.Content = New-Object Net.Http.StringContent $line, $utf8, 'application/json'
        [void]$req.Headers.TryAddWithoutValidation('Accept', 'application/json, text/event-stream')
        [void]$req.Headers.TryAddWithoutValidation('Authorization', "Bearer $env:MCP_TOKEN")
        if ($version) { [void]$req.Headers.TryAddWithoutValidation('MCP-Protocol-Version', $version) }
        $res = $http.SendAsync($req, [Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
        [void]$res.EnsureSuccessStatusCode()
        $body = New-Object IO.StreamReader ($res.Content.ReadAsStreamAsync().GetAwaiter().GetResult()), $utf8
        $sse = "$($res.Content.Headers.ContentType)" -like 'text/event-stream*'
        while ($null -ne ($part = $body.ReadLine())) {
            if ($sse) { if ($part -notlike 'data:*') { continue }; $part = $part.Substring(5).Trim() }
            if (-not $part) { continue }
            if (-not $version -and $part -match '"protocolVersion"\s*:\s*"([^"]+)"') { $version = $Matches[1] }
            $out.WriteLine($part)
        }
    } catch {
        [Console]::Error.WriteLine($_.Exception.Message)
        if ($null -ne $id) { $out.WriteLine((@{jsonrpc='2.0'; id=$id; error=@{code=-32000; message=$_.Exception.Message}} | ConvertTo-Json -Compress)) }
    }
}
