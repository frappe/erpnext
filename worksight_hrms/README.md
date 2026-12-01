# WorkSight HRMS (`worksight_hrms`)

Frappe custom app connecting **WorkSight API 1.0.0** (`https://worksight.hashnate.com/api/v1`) with **ERPNext + Frappe HRMS**:

```text
WorkSight Face Recognition & Cloud API (https://worksight.hashnate.com/api/v1)
   │
   ├──► Live Webhooks: POST /api/method/worksight_hrms.api.webhook.receive_checkin
   │       • Events: employee.arrived (IN), employee.came_back (IN),
   │                 employee.went_away (OUT), webhook.test
   │       • Signature: X-WorkSight-Signature: t=<unix>,v1=<hmac_sha256>
   │
   └──► Hourly / On-Demand API Sync (worksight_client.py):
           • GET /departments & /work-schedules ──► Department & Shift Type
           • GET /employees                     ──► Employee (matched by employeeCode)
           • GET /attendance                    ──► Employee Checkin (cursor + updatedSince)
           • GET /timesheets                    ──► WorkSight Daily Timesheet (insideMinutes, awayMinutes)
           • GET /presence/now                  ──► Live office board (IN_OFFICE / AWAY / NOT_SEEN_TODAY)
           • PUT /employees/{employeeCode}      ──► Push / deactivate Employee in WorkSight
           • POST /employees/{code}/enrolment-link ──► Phone face-enrolment link
           • POST /attendance/check-in|out      ──► Manual off-site punches (+offset ISO 8601)
   │
   ▼  (Submitted Attendance)
[2] Attendance.before_submit / on_submit
       • Applies WorkSight /timesheets inside_hours (excluding time away) for payroll hours
       • Creates WorkSight Late Record & WorkSight Overtime Record
   │
   ▼  (Approved / Submitted)
[3] Payroll Sync ──► HRMS Additional Salary (Deduction / Earning)
```

> Face photos, face data, and camera video remain inside WorkSight; this app consumes attendance, timesheet, and organization APIs only.

## Installation (Frappe Bench)

Install directly from the standalone plugin branch `worksight-hrms` on `Hashnate/ERPnext_Master`:

```bash
bench get-app --branch worksight-hrms https://github.com/Hashnate/ERPnext_Master.git
bench --site <your-site> install-app worksight_hrms
bench --site <your-site> migrate
```

Or install locally from a cloned monorepo:

```bash
bench get-app --soft-link /path/to/ERPnext_Master/worksight_hrms
bench --site <your-site> install-app worksight_hrms
bench --site <your-site> migrate
```

**Prerequisites:** `erpnext` and `hrms` must be installed on the site.

On `install-app`, the `after_install` hook automatically creates the default **Late Deduction** (`WSLD`) and **Overtime** (`WSOT`) Salary Components (if missing), links them in **WorkSight Settings**, and registers the **WorkSight HRMS** Desk Workspace.

## Configuration (`WorkSight Settings`)

1. Open **WorkSight HRMS** Workspace (`/desk/worksight-hrms`) or **WorkSight Settings** (`/desk/worksight-settings`).
2. Under **WorkSight API Connection**:
   - **WorkSight API Base URL**: `https://worksight.hashnate.com/api/v1` (HTTPS required)
   - **WorkSight API Key**: `ws_live_...`
   - **Default Company**: e.g. `Hashnate`
   - **Away Threshold (Minutes)**: `15` (used for `/timesheets`, `/presence/now`, and webhooks)
   - Enable **Enable Hourly WorkSight API Sync**, **Auto-Create Missing Employees from WorkSight**, and **Use WorkSight Timesheets for Payroll Hours**.
3. Under **Webhook Security & Deduplication**:
   - **Webhook Secret**: `whsec_...` (automatically stored by `register_worksight_webhook`)
   - **Default Office Timezone**: `Asia/Colombo`
4. Under **Late Arrival Policy** & **Overtime Policy**:
   - Verify **Late Deduction Salary Component** (`Late Deduction`) and **Overtime Salary Component** (`Overtime`).
5. Use the **Actions** menu on **WorkSight Settings** for **Sync All**, **Sync Timesheets**, **Register Live Webhook**, **Test Webhook Delivery**, **View Webhook Deliveries**, **Live Office Presence**, **Sync Payroll Inputs**, and **Initialize Default Components**.

## Connecting Real WorkSight & Removing Dummy Data (Local Bench)

From `ERPnext_Master/worksight_hrms`:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\connect_real_worksight.ps1
```

## Deploying & Plugging Into Live Frappe Cloud (`https://hrms-plg-akc.nvi.frappe.cloud/`)

1. **Plugin branch on GitHub** (`Hashnate/ERPnext_Master`, branch `worksight-hrms`):
   - Frappe Cloud requires `pyproject.toml` at the repository/branch root. The `worksight-hrms` branch is split from `afham`'s `worksight_hrms/` subtree so `pyproject.toml` sits at the root.
2. **Frappe Cloud Private Bench**:
   - Add `Hashnate/ERPnext_Master` (branch **`worksight-hrms`**) from GitHub to your Private Bench (alongside `frappe`, `erpnext`, `hrms`) and **Deploy Bench**.
   - Install `worksight_hrms` on your site (test on a staging clone first, then `https://hrms-plg-akc.nvi.frappe.cloud/`).
   - Confirm **Scheduler** is enabled on the site.
3. **Configure & Register Live Webhook**:
   - Open `https://hrms-plg-akc.nvi.frappe.cloud/app/worksight-settings`.
   - Enter your **WorkSight API Key**, **Default Company**, and Salary Components (`Late Deduction`, `Overtime`), then **Save**.
   - Click **Actions → Register Live Webhook**, then **Actions → Test Webhook Delivery**, and **Actions → Sync All**.
   - Or run the non-destructive Frappe Cloud setup script:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\connect_frappe_cloud.ps1 -SiteUrl "https://hrms-plg-akc.nvi.frappe.cloud"
```

## Running Tests

```bash
python -m unittest discover -s worksight_hrms/tests -v
```
