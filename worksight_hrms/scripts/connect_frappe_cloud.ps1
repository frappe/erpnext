param(
    [string]$SiteUrl = "https://hrms-plg-akc.nvi.frappe.cloud",
    [string]$ApiKey,
    [string]$FrappeApiToken,
    [string]$DefaultCompany,
    [string]$Username = "Administrator",
    [string]$FromDate,
    [string]$ToDate = (Get-Date -Format "yyyy-MM-dd"),
    [int]$AwayAfterMinutes = 15,
    [switch]$AutoCreateEmployees,
    [switch]$AutoApproveLate,
    [switch]$AutoApproveOvertime,
    [switch]$AutoSubmitAdditionalSalary,
    [switch]$RunSync
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$SiteUrl = $SiteUrl.TrimEnd("/")
if (-not $SiteUrl.StartsWith("https://")) {
    throw "SiteUrl must start with https:// (got: $SiteUrl)"
}

if (-not $ApiKey) {
    $keySecure = Read-Host "Enter WorkSight API Key (ws_live_...)" -AsSecureString
    $ApiKey = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($keySecure)
    )
}

$authHeaders = @{}
$wsSession = $null

if ($FrappeApiToken) {
    $authHeaders["Authorization"] = "token $($FrappeApiToken.Trim())"
    Write-Host "`n--- Using Frappe API Token against $SiteUrl ---" -ForegroundColor Cyan
} else {
    $pwdSecure = Read-Host "Enter ERPNext password for $Username on $SiteUrl" -AsSecureString
    $pwdPlain = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($pwdSecure)
    )

    Write-Host "`n--- Logging in to $SiteUrl ---" -ForegroundColor Cyan
    Invoke-RestMethod -Uri "$SiteUrl/api/method/login" -Method Post -SessionVariable wsSession `
        -Body @{ usr = $Username; pwd = $pwdPlain } | Out-Null

    # Fetch CSRF token for Frappe Cloud cookie-session POST/PUT requests
    $appPage = Invoke-WebRequest -Uri "$SiteUrl/app" -WebSession $wsSession -UseBasicParsing
    if ($appPage.Content -match 'csrf_token\s*[:=]\s*"([^"]+)"') {
        $authHeaders["X-Frappe-CSRF-Token"] = $Matches[1]
    }
}

function Invoke-FrappeApi($path, $method = "Get", $bodyObj = $null) {
    $params = @{
        Uri     = "$SiteUrl$path"
        Method  = $method
        Headers = $authHeaders
    }
    if ($wsSession) {
        $params["WebSession"] = $wsSession
    }
    if ($null -ne $bodyObj) {
        $params["ContentType"] = "application/json"
        $params["Body"] = $(if ($bodyObj -is [string]) { $bodyObj } else { $bodyObj | ConvertTo-Json -Depth 6 })
    }
    Invoke-RestMethod @params
}

function Get-FrappeDocs($doctype, $filtersJson, $fieldsJson = '["name"]') {
    $dt = [Uri]::EscapeDataString($doctype)
    $filters = [Uri]::EscapeDataString($filtersJson)
    $fields = [Uri]::EscapeDataString($fieldsJson)
    (Invoke-FrappeApi "/api/resource/$dt`?fields=$fields&filters=$filters&limit_page_length=200").data
}

function Ensure-SalaryComponent($name, $type) {
    $dt = [Uri]::EscapeDataString("Salary Component")
    $dn = [Uri]::EscapeDataString($name)
    try {
        Invoke-FrappeApi "/api/resource/$dt/$dn" | Out-Null
        Write-Host "Salary Component '$name' ($type) already exists." -ForegroundColor DarkGreen
    } catch {
        $body = @{
            salary_component        = $name
            salary_component_abbr   = $(if ($type -eq "Deduction") { "WSLD" } else { "WSOT" })
            type                    = $type
            depends_on_payment_days = 0
        }
        Invoke-FrappeApi "/api/resource/$dt" "Post" $body | Out-Null
        Write-Host "Created Salary Component '$name' ($type)." -ForegroundColor Green
    }
}

if (-not $DefaultCompany) {
    $companies = Get-FrappeDocs "Company" '[]' '["name"]'
    if ($companies.Count -eq 0) {
        throw "No Company found on $SiteUrl. Pass -DefaultCompany explicitly."
    }
    $DefaultCompany = $companies[0].name
    Write-Host "Using Company: $DefaultCompany" -ForegroundColor Cyan
}

Write-Host "`n--- Verifying Payroll Salary Components ---" -ForegroundColor Cyan
Ensure-SalaryComponent -name "Late Deduction" -type "Deduction"
Ensure-SalaryComponent -name "Overtime" -type "Earning"

$webhookUrl = "$SiteUrl/api/method/worksight_hrms.api.webhook.receive_checkin"

Write-Host "`n--- Configuring WorkSight Settings (Live Safe Defaults) ---" -ForegroundColor Cyan
$settingsBody = @{
    enabled                          = 1
    api_base_url                     = "https://worksight.hashnate.com/api/v1"
    api_key                          = $ApiKey
    default_company                  = $DefaultCompany
    away_after_minutes               = $AwayAfterMinutes
    public_webhook_url               = $webhookUrl
    enable_api_polling_sync          = 1
    auto_create_missing_employees    = $(if ($AutoCreateEmployees) { 1 } else { 0 })
    use_timesheets_for_payroll_hours = 1
    default_timezone                 = "Asia/Colombo"
    employee_match_field             = "attendance_device_id"
    default_log_type_mode            = "Use Payload or Alternate"
    auto_trigger_shift_sync          = 1
    enable_late_tracking             = 1
    late_grace_minutes               = 0
    late_deduction_mode              = "Hourly Rate"
    late_salary_component            = "Late Deduction"
    require_approval_for_late        = $(if ($AutoApproveLate) { 0 } else { 1 })
    enable_overtime_tracking         = 1
    overtime_threshold_minutes       = 30
    overtime_rounding_minutes        = 15
    overtime_rate_mode               = "From Base Salary Hourly Rate"
    overtime_multiplier              = 1.5
    holiday_overtime_multiplier      = 2.0
    overtime_salary_component        = "Overtime"
    require_approval_for_overtime    = $(if ($AutoApproveOvertime) { 0 } else { 1 })
    auto_submit_additional_salary    = $(if ($AutoSubmitAdditionalSalary) { 1 } else { 0 })
}

Invoke-FrappeApi "/api/resource/WorkSight%20Settings/WorkSight%20Settings" "Put" $settingsBody | Out-Null
Write-Host "WorkSight Settings saved on $SiteUrl" -ForegroundColor Green

Write-Host "`n--- Registering Live HTTPS Webhook ---" -ForegroundColor Cyan
$regRes = Invoke-FrappeApi "/api/method/worksight_hrms.worksight_hrms.services.worksight_client.register_worksight_webhook" "Post" @{
    public_url     = $webhookUrl
    away_after_min = $AwayAfterMinutes
}
$regRes.message | ConvertTo-Json -Depth 4

Write-Host "`n--- Sending WorkSight Webhook Test Ping ---" -ForegroundColor Cyan
$testRes = Invoke-FrappeApi "/api/method/worksight_hrms.worksight_hrms.services.worksight_client.test_worksight_webhook" "Post" "{}"
$testRes.message | ConvertTo-Json -Depth 4

if ($RunSync) {
    if (-not $FromDate) {
        $FromDate = (Get-Date).AddDays(-3).ToString("yyyy-MM-dd")
    }
    Write-Host "`n--- Running WorkSight Sync ($FromDate to $ToDate) ---" -ForegroundColor Cyan
    $syncRes = Invoke-FrappeApi "/api/method/worksight_hrms.worksight_hrms.services.worksight_client.sync_all" "Post" @{
        from_date               = $FromDate
        to_date                 = $ToDate
        process_auto_attendance = 1
        finalize_today          = 0
    }
    $syncRes.message | ConvertTo-Json -Depth 6
}

Write-Host "`nDone. Review WorkSight Checkin Log at $SiteUrl/app/worksight-checkin-log" -ForegroundColor Green
