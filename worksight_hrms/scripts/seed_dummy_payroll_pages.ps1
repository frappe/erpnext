param(
    [string]$BaseUrl = "http://localhost:8000",
    [string]$Company,
    [switch]$Cleanup,
    [switch]$DraftOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$BaseUrl = $BaseUrl.TrimEnd("/")

$pwdSecure = Read-Host "Enter ERPNext Administrator password" -AsSecureString
$pwdPlain = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($pwdSecure)
)

# 1. Log in to ERPNext Desk session (never contacts external WorkSight API)
Invoke-RestMethod -Uri "$BaseUrl/api/method/login" -Method Post -SessionVariable wsSession `
    -Body @{ usr = "Administrator"; pwd = $pwdPlain } | Out-Null

function Get-FrappeDocs($doctype, $filtersJson, $fieldsJson = '["name","docstatus"]') {
    $dt = [Uri]::EscapeDataString($doctype)
    $filters = [Uri]::EscapeDataString($filtersJson)
    $fields = [Uri]::EscapeDataString($fieldsJson)
    (Invoke-RestMethod -Uri "$BaseUrl/api/resource/$dt`?fields=$fields&filters=$filters&limit_page_length=200" `
        -WebSession $wsSession).data
}

function Get-FrappeDoc($doctype, $name) {
    $dt = [Uri]::EscapeDataString($doctype)
    $dn = [Uri]::EscapeDataString($name)
    try {
        return (Invoke-RestMethod -Uri "$BaseUrl/api/resource/$dt/$dn" -WebSession $wsSession).data
    } catch {
        return $null
    }
}

function New-FrappeDoc($doctype, $bodyHashtable) {
    $dt = [Uri]::EscapeDataString($doctype)
    $json = $bodyHashtable | ConvertTo-Json -Depth 6
    (Invoke-RestMethod -Uri "$BaseUrl/api/resource/$dt" -Method Post `
        -WebSession $wsSession -ContentType "application/json" -Body $json).data
}

function Submit-FrappeDocSafe($doctype, $name) {
    $dt = [Uri]::EscapeDataString($doctype)
    $dn = [Uri]::EscapeDataString($name)
    try {
        return (Invoke-RestMethod -Uri "$BaseUrl/api/resource/$dt/$dn" -Method Put `
            -WebSession $wsSession -ContentType "application/json" -Body '{"docstatus":1}').data
    } catch {
        Write-Warning "Kept $doctype '$name' as Draft because submit failed: $($_.Exception.Message)"
        return (Get-FrappeDoc $doctype $name)
    }
}

function Cancel-And-Delete($doctype, $name, $docstatus) {
    $dt = [Uri]::EscapeDataString($doctype)
    $dn = [Uri]::EscapeDataString($name)
    if ($docstatus -eq 1) {
        Invoke-RestMethod -Uri "$BaseUrl/api/resource/$dt/$dn" -Method Put -WebSession $wsSession `
            -ContentType "application/json" -Body '{"docstatus":2}' | Out-Null
    }
    Invoke-RestMethod -Uri "$BaseUrl/api/resource/$dt/$dn" -Method Delete -WebSession $wsSession | Out-Null
}

$dummyShiftNames = @(
    "Dummy Day Shift",
    "Dummy Morning Support Shift",
    "Dummy Night Operations Shift"
)
$dummyDeviceIds = @("WS-DUMMY-101", "WS-DUMMY-102", "WS-DUMMY-103")
$dummyDepartmentPrefixes = @("Dummy Engineering", "Dummy Support", "Dummy Operations")
$dummySalaryStructureName = "WS Dummy Payroll Structure"

if ($Cleanup) {
    Write-Host "`n--- Removing Dummy Test Data (Real Records Untouched) ---" -ForegroundColor Yellow

    $dummyEmps = Get-FrappeDocs "Employee" ('[["attendance_device_id","in",{0}]]' -f ($dummyDeviceIds | ConvertTo-Json -Compress)) '["name","department"]'
    $dummyEmpNames = @($dummyEmps | ForEach-Object { $_.name })

    if ($dummyEmpNames.Count -gt 0) {
        $empFilter = ('[["employee","in",{0}]]' -f ($dummyEmpNames | ConvertTo-Json -Compress))

        foreach ($dt in @("Salary Slip", "WorkSight Late Record", "WorkSight Overtime Record", "Additional Salary", "Attendance")) {
            foreach ($doc in (Get-FrappeDocs $dt $empFilter)) {
                Cancel-And-Delete $dt $doc.name $doc.docstatus
                Write-Host "Removed $dt $($doc.name)"
            }
        }
    }

    # Remove Payroll Entries tagged to Dummy departments or referencing dummy employees
    $allPayrollEntries = Get-FrappeDocs "Payroll Entry" '[]' '["name","department","docstatus"]'
    foreach ($pe in $allPayrollEntries) {
        $isDummyDept = $false
        foreach ($prefix in $dummyDepartmentPrefixes) {
            if ($pe.department -and $pe.department.StartsWith($prefix)) {
                $isDummyDept = $true
                break
            }
        }
        $hasDummyEmp = $false
        if (-not $isDummyDept -and $dummyEmpNames.Count -gt 0) {
            $fullPe = Get-FrappeDoc "Payroll Entry" $pe.name
            if ($fullPe -and $fullPe.employees) {
                foreach ($row in $fullPe.employees) {
                    if ($dummyEmpNames -contains $row.employee) {
                        $hasDummyEmp = $true
                        break
                    }
                }
            }
        }
        if ($isDummyDept -or $hasDummyEmp) {
            Cancel-And-Delete "Payroll Entry" $pe.name $pe.docstatus
            Write-Host "Removed Payroll Entry $($pe.name)"
        }
    }

    if ($dummyEmpNames.Count -gt 0) {
        $empFilter = ('[["employee","in",{0}]]' -f ($dummyEmpNames | ConvertTo-Json -Compress))
        foreach ($doc in (Get-FrappeDocs "Employee Checkin" $empFilter '["name"]')) {
            Cancel-And-Delete "Employee Checkin" $doc.name 0
            Write-Host "Removed Employee Checkin $($doc.name)"
        }
        foreach ($doc in (Get-FrappeDocs "Salary Structure Assignment" $empFilter '["name","docstatus"]')) {
            Cancel-And-Delete "Salary Structure Assignment" $doc.name $doc.docstatus
            Write-Host "Removed Salary Structure Assignment $($doc.name)"
        }
        foreach ($emp in $dummyEmps) {
            Cancel-And-Delete "Employee" $emp.name 0
            Write-Host "Removed Employee $($emp.name)"
        }
    }

    foreach ($shiftName in $dummyShiftNames) {
        $shiftDoc = Get-FrappeDoc "Shift Type" $shiftName
        if ($shiftDoc) {
            Cancel-And-Delete "Shift Type" $shiftName 0
            Write-Host "Removed Shift Type $shiftName"
        }
    }

    $ssDoc = Get-FrappeDoc "Salary Structure" $dummySalaryStructureName
    if ($ssDoc) {
        Cancel-And-Delete "Salary Structure" $ssDoc.name $ssDoc.docstatus
        Write-Host "Removed Salary Structure $($ssDoc.name)"
    }

    foreach ($prefix in $dummyDepartmentPrefixes) {
        $depts = Get-FrappeDocs "Department" ('[["department_name","=","{0}"]]' -f $prefix) '["name"]'
        foreach ($dept in $depts) {
            Cancel-And-Delete "Department" $dept.name 0
            Write-Host "Removed Department $($dept.name)"
        }
    }

    Write-Host "`nDummy data cleanup complete. Real records remain unchanged." -ForegroundColor Green
    return
}

# 2. Discover target Company (without altering WorkSight Settings)
if (-not $Company) {
    $wsSettings = Get-FrappeDoc "WorkSight Settings" "WorkSight Settings"
    if ($wsSettings -and $wsSettings.default_company) {
        $Company = $wsSettings.default_company
    }
}
if (-not $Company) {
    $gd = Get-FrappeDoc "Global Defaults" "Global Defaults"
    if ($gd -and $gd.default_company) {
        $Company = $gd.default_company
    }
}
if (-not $Company) {
    $companies = Get-FrappeDocs "Company" '[]' '["name"]'
    if ($companies.Count -eq 0) {
        throw "No Company found in ERPNext. Please pass -Company or create a Company first."
    }
    $Company = $companies[0].name
}

$companyDoc = Get-FrappeDoc "Company" $Company
if (-not $companyDoc) {
    throw "Company '$Company' not found on $BaseUrl."
}
$currency = if ($companyDoc.default_currency) { $companyDoc.default_currency } else { "LKR" }

# Discover payable account & cost center for Payroll Entry
$payableAccount = $companyDoc.default_payable_account
if (-not $payableAccount) {
    $payAccounts = Get-FrappeDocs "Account" ('[["company","=","{0}"],["account_type","=","Payable"],["is_group","=",0]]' -f $Company) '["name"]'
    if ($payAccounts.Count -gt 0) {
        $payableAccount = $payAccounts[0].name
    }
}
$costCenter = $companyDoc.cost_center
if (-not $costCenter) {
    $costCenters = Get-FrappeDocs "Cost Center" ('[["company","=","{0}"],["is_group","=",0]]' -f $Company) '["name"]'
    if ($costCenters.Count -gt 0) {
        $costCenter = $costCenters[0].name
    }
}

Write-Host "`nSeeding dummy unit-test data into $BaseUrl (Company: $Company, Currency: $currency)..." -ForegroundColor Cyan

# 3. Ensure required Salary Components exist (create only if missing)
foreach ($comp in @(
    @{ name = "Basic"; type = "Earning" },
    @{ name = "Overtime Pay"; type = "Earning" },
    @{ name = "Late Deduction"; type = "Deduction" }
)) {
    $existingComp = Get-FrappeDoc "Salary Component" $comp.name
    if (-not $existingComp) {
        New-FrappeDoc "Salary Component" @{
            salary_component      = $comp.name
            salary_component_abbr = ($comp.name -replace '[^A-Za-z]', '').Substring(0, [Math]::Min(4, ($comp.name -replace '[^A-Za-z]', '').Length)).ToUpper()
            type                  = $comp.type
        } | Out-Null
        Write-Host "Created Salary Component: $($comp.name)"
    }
}

# 4. Ensure Dummy Salary Structure exists
$ssDoc = Get-FrappeDoc "Salary Structure" $dummySalaryStructureName
if (-not $ssDoc) {
    $ssDoc = New-FrappeDoc "Salary Structure" @{
        __newname         = $dummySalaryStructureName
        company           = $Company
        currency          = $currency
        is_active         = "Yes"
        payroll_frequency = "Monthly"
        docstatus         = 1
        earnings          = @(@{ salary_component = "Basic"; amount_based_on_formula = 1; formula = "base" })
    }
    Write-Host "Created Salary Structure: $($ssDoc.name)"
}

# 5. Page 1: Shift Type (/desk/shift-type) - 3 dummy records
$shiftSpecs = @(
    @{
        name        = "Dummy Day Shift"
        start_time  = "09:00:00"
        end_time    = "17:00:00"
        grace       = 15
    },
    @{
        name        = "Dummy Morning Support Shift"
        start_time  = "08:00:00"
        end_time    = "16:00:00"
        grace       = 10
    },
    @{
        name        = "Dummy Night Operations Shift"
        start_time  = "22:00:00"
        end_time    = "06:00:00"
        grace       = 20
    }
)

foreach ($s in $shiftSpecs) {
    $existingShift = Get-FrappeDoc "Shift Type" $s.name
    if (-not $existingShift) {
        New-FrappeDoc "Shift Type" @{
            __newname                              = $s.name
            start_time                             = $s.start_time
            end_time                               = $s.end_time
            enable_auto_attendance                 = 1
            determine_check_in_and_check_out       = "Alternating entries as IN and OUT during the same shift"
            working_hours_calculation_based_on     = "First Check-in and Last Check-out"
            begin_check_in_before_shift_start_time = 60
            allow_check_out_after_shift_end_time   = 240
            process_attendance_after               = "2026-11-01"
            enable_late_entry_marking              = 1
            late_entry_grace_period                = $s.grace
        } | Out-Null
        Write-Host "Created Shift Type: $($s.name) (Grace: $($s.grace)m)"
    } else {
        Write-Host "Shift Type already exists: $($s.name)"
    }
}

# 6. Page 2: Employee (/desk/employee) - 3 dummy records (+ Departments & Salary Structure Assignments)
$employeeSpecs = @(
    @{
        device_id  = "WS-DUMMY-101"
        first_name = "Kasun"
        last_name  = "Perera"
        department = "Dummy Engineering"
        shift      = "Dummy Day Shift"
        base       = 208000
    },
    @{
        device_id  = "WS-DUMMY-102"
        first_name = "Nimali"
        last_name  = "Silva"
        department = "Dummy Support"
        shift      = "Dummy Morning Support Shift"
        base       = 260000
    },
    @{
        device_id  = "WS-DUMMY-103"
        first_name = "Ruwan"
        last_name  = "Fernando"
        department = "Dummy Operations"
        shift      = "Dummy Night Operations Shift"
        base       = 312000
    }
)

$empMap = @{}
foreach ($e in $employeeSpecs) {
    $deptMatches = Get-FrappeDocs "Department" ('[["department_name","=","{0}"],["company","=","{1}"]]' -f $e.department, $Company) '["name"]'
    if ($deptMatches.Count -gt 0) {
        $deptName = $deptMatches[0].name
    } else {
        $deptDoc = New-FrappeDoc "Department" @{
            department_name = $e.department
            company         = $Company
        }
        $deptName = $deptDoc.name
    }

    $existingEmp = Get-FrappeDocs "Employee" ('[["attendance_device_id","=","{0}"]]' -f $e.device_id) '["name","employee_name","department"]'
    if ($existingEmp.Count -gt 0) {
        $empDoc = $existingEmp[0]
        Write-Host "Employee already exists: $($empDoc.name) ($($e.device_id))"
    } else {
        $empDoc = New-FrappeDoc "Employee" @{
            first_name           = $e.first_name
            last_name            = $e.last_name
            gender               = "Prefer not to say"
            date_of_birth        = "1995-01-01"
            date_of_joining      = "2026-01-01"
            company              = $Company
            department           = $deptName
            status               = "Active"
            attendance_device_id = $e.device_id
            employee_number      = $e.device_id
            default_shift        = $e.shift
        }
        Write-Host "Created Employee: $($empDoc.name) ($($e.first_name) $($e.last_name) / $($e.device_id))"
    }

    $empMap[$e.device_id] = @{
        name          = $empDoc.name
        employee_name = if ($empDoc.employee_name) { $empDoc.employee_name } else { "$($e.first_name) $($e.last_name)" }
        department    = $deptName
        shift         = $e.shift
        base          = $e.base
    }

    $ssaExisting = Get-FrappeDocs "Salary Structure Assignment" ('[["employee","=","{0}"],["docstatus","=",1]]' -f $empDoc.name) '["name"]'
    if ($ssaExisting.Count -eq 0) {
        New-FrappeDoc "Salary Structure Assignment" @{
            employee         = $empDoc.name
            salary_structure = $ssDoc.name
            company          = $Company
            currency         = $currency
            from_date        = "2026-01-01"
            base             = $e.base
            docstatus        = 1
        } | Out-Null
        Write-Host "Created Salary Structure Assignment for $($empDoc.name) (Base: $($e.base))"
    }
}

# 7. Page 3: Additional Salary (/desk/additional-salary) - 4 dummy records (Late Deduction & Overtime Pay)
$addSalarySpecs = @(
    @{ device_id = "WS-DUMMY-101"; component = "Late Deduction"; date = "2026-11-24"; amount = 500 },
    @{ device_id = "WS-DUMMY-101"; component = "Overtime Pay";   date = "2026-11-24"; amount = 2250 },
    @{ device_id = "WS-DUMMY-102"; component = "Late Deduction"; date = "2026-11-25"; amount = 625 },
    @{ device_id = "WS-DUMMY-103"; component = "Overtime Pay";   date = "2026-11-26"; amount = 3375 }
)

$createdAddSalaries = @()
foreach ($a in $addSalarySpecs) {
    $empInfo = $empMap[$a.device_id]
    $filter = ('[["employee","=","{0}"],["salary_component","=","{1}"],["payroll_date","=","{2}"],["docstatus","!=",2]]' -f $empInfo.name, $a.component, $a.date)
    $existingAs = Get-FrappeDocs "Additional Salary" $filter '["name","amount","docstatus"]'
    if ($existingAs.Count -gt 0) {
        $createdAddSalaries += $existingAs[0]
        Write-Host "Additional Salary already exists: $($existingAs[0].name)"
    } else {
        $asDoc = New-FrappeDoc "Additional Salary" @{
            employee                          = $empInfo.name
            company                           = $Company
            salary_component                  = $a.component
            payroll_date                      = $a.date
            amount                            = $a.amount
            currency                          = $currency
            overwrite_salary_structure_amount = 0
            docstatus                         = 1
        }
        $createdAddSalaries += $asDoc
        Write-Host "Created Additional Salary: $($asDoc.name) ($($empInfo.name) | $($a.component) = $($a.amount))"
    }
}

# 8. Page 4: Payroll Entry (/desk/payroll-entry) - 3 dummy records (one per Dummy Department)
$payrollStart = "2026-11-01"
$payrollEnd = "2026-11-30"
$payrollPosting = "2026-11-30"

$payrollEntryMap = @{}
foreach ($deviceId in $dummyDeviceIds) {
    $empInfo = $empMap[$deviceId]
    $peFilter = ('[["company","=","{0}"],["department","=","{1}"],["start_date","=","{2}"],["end_date","=","{3}"],["docstatus","!=",2]]' -f $Company, $empInfo.department, $payrollStart, $payrollEnd)
    $existingPe = Get-FrappeDocs "Payroll Entry" $peFilter '["name","status","docstatus"]'
    if ($existingPe.Count -gt 0) {
        $peDoc = $existingPe[0]
        Write-Host "Payroll Entry already exists: $($peDoc.name)"
    } else {
        $pePayload = @{
            company           = $Company
            department        = $empInfo.department
            currency          = $currency
            exchange_rate     = 1.0
            payroll_frequency = "Monthly"
            posting_date      = $payrollPosting
            start_date        = $payrollStart
            end_date          = $payrollEnd
            employees         = @(
                @{
                    employee      = $empInfo.name
                    employee_name = $empInfo.employee_name
                    department    = $empInfo.department
                }
            )
            docstatus         = 0
        }
        if ($payableAccount) { $pePayload["payroll_payable_account"] = $payableAccount }
        if ($costCenter)     { $pePayload["cost_center"] = $costCenter }

        $peDoc = New-FrappeDoc "Payroll Entry" $pePayload
        if (-not $DraftOnly) {
            $peDoc = Submit-FrappeDocSafe "Payroll Entry" $peDoc.name
        }
        Write-Host "Created Payroll Entry: $($peDoc.name) (Dept: $($empInfo.department), DocStatus: $($peDoc.docstatus))"
    }
    $payrollEntryMap[$deviceId] = $peDoc.name
}

# 9. Page 5: Salary Slip (/desk/salary-slip) - 3 dummy records (pulling Additional Salary inputs)
$createdSlips = @()
foreach ($deviceId in $dummyDeviceIds) {
    $empInfo = $empMap[$deviceId]
    $slipFilter = ('[["employee","=","{0}"],["start_date","=","{1}"],["end_date","=","{2}"],["docstatus","!=",2]]' -f $empInfo.name, $payrollStart, $payrollEnd)
    $existingSlip = Get-FrappeDocs "Salary Slip" $slipFilter '["name","gross_pay","total_deduction","net_pay","docstatus"]'
    if ($existingSlip.Count -gt 0) {
        $slipDoc = $existingSlip[0]
        Write-Host "Salary Slip already exists: $($slipDoc.name)"
    } else {
        $slipDoc = New-FrappeDoc "Salary Slip" @{
            employee          = $empInfo.name
            company           = $Company
            payroll_frequency = "Monthly"
            posting_date      = $payrollPosting
            start_date        = $payrollStart
            end_date          = $payrollEnd
            payroll_entry     = $payrollEntryMap[$deviceId]
            docstatus         = 0
        }
        if (-not $DraftOnly) {
            $slipDoc = Submit-FrappeDocSafe "Salary Slip" $slipDoc.name
        }
        Write-Host "Created Salary Slip: $($slipDoc.name) (Gross: $($slipDoc.gross_pay) | Deduction: $($slipDoc.total_deduction) | Net: $($slipDoc.net_pay))"
    }
    $createdSlips += $slipDoc
}

Write-Host "`n--- Summary of Dummy Records Visible on Desk ---" -ForegroundColor Green
Write-Host ("Shift Type       : 3  -> {0}/desk/shift-type" -f $BaseUrl)
Write-Host ("Employee         : {0}  -> {1}/desk/employee" -f $empMap.Count, $BaseUrl)
Write-Host ("Additional Salary: {0}  -> {1}/desk/additional-salary" -f $createdAddSalaries.Count, $BaseUrl)
Write-Host ("Payroll Entry    : {0}  -> {1}/desk/payroll-entry" -f $payrollEntryMap.Count, $BaseUrl)
Write-Host ("Salary Slip      : {0}  -> {1}/desk/salary-slip" -f $createdSlips.Count, $BaseUrl)
Write-Host "`nTo remove only these dummy records later without touching real data, run with -Cleanup." -ForegroundColor Yellow
