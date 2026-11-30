param(
    [string]$BaseUrl = "http://localhost:8000",
    [string]$EmployeeCode = "WS-DUMMY-101",
    [string]$WebhookSecret = "worksight-local-test-secret",
    [string]$ArriveTime = (Get-Date -Format "yyyy-MM-dd") + "T09:45:00+05:30",
    [string]$LeaveTime = (Get-Date -Format "yyyy-MM-dd") + "T19:00:00+05:30",
    [switch]$SendTestPingOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$BaseUrl = $BaseUrl.TrimEnd("/")
$endpoint = "$BaseUrl/api/method/worksight_hrms.api.webhook.receive_checkin"

function Send-SignedWebhook([hashtable]$PayloadObj) {
    $jsonBody = $PayloadObj | ConvertTo-Json -Depth 6 -Compress
    $ts = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds().ToString()
    $signedString = "$ts.$jsonBody"

    $hmac = [System.Security.Cryptography.HMACSHA256]::new([System.Text.Encoding]::UTF8.GetBytes($WebhookSecret))
    try {
        $hashBytes = $hmac.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($signedString))
    } finally {
        $hmac.Dispose()
    }
    $sigHex = ([System.BitConverter]::ToString($hashBytes) -replace "-", "").ToLowerInvariant()
    $sigHeader = "t=$ts,v1=$sigHex"

    Write-Host "POST $endpoint ($($PayloadObj.event))" -ForegroundColor Cyan
    $resp = Invoke-RestMethod -Uri $endpoint -Method Post -ContentType "application/json" `
        -Headers @{ "X-WorkSight-Signature" = $sigHeader } -Body $jsonBody
    $resp | ConvertTo-Json -Depth 6
}

if ($SendTestPingOnly) {
    $pingId = "evt-test-$([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds())"
    Send-SignedWebhook @{
        id        = $pingId
        event     = "webhook.test"
        createdAt = (Get-Date).ToString("o")
    }
    exit 0
}

$stamp = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()

Write-Host "`n--- 1. Simulating employee.arrived (IN) for $EmployeeCode ---" -ForegroundColor Green
Send-SignedWebhook @{
    id        = "evt-local-in-$stamp"
    event     = "employee.arrived"
    createdAt = $ArriveTime
    data      = @{
        employeeCode = $EmployeeCode
        at           = $ArriveTime
        device_id    = "CAM-LOCAL-01"
        location     = "Main Gate"
        confidence   = 0.99
    }
}

Write-Host "`n--- 2. Simulating employee.went_away (OUT) for $EmployeeCode ---" -ForegroundColor Green
Send-SignedWebhook @{
    id        = "evt-local-out-$stamp"
    event     = "employee.went_away"
    createdAt = $LeaveTime
    data      = @{
        employeeCode = $EmployeeCode
        at           = $LeaveTime
        device_id    = "CAM-LOCAL-01"
        location     = "Main Gate"
        confidence   = 0.98
    }
}

Write-Host "`nCheck results at: $BaseUrl/desk/worksight-checkin-log and $BaseUrl/desk/employee-checkin" -ForegroundColor Yellow
