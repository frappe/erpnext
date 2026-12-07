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

## Installation & Auto-Plug Setup (Frappe Bench — All Versions)

**Prerequisites:** `erpnext` (any version: v14, v15, v16, or v17-dev) must be installed on the target site. (`hrms` is optional; if installed, payroll/attendance sync hooks into `Salary Component` and `Additional Salary` automatically.)

### Option A: Direct `bench get-app` (Recommended for New Sites)

Install directly from the standalone plugin branch `worksight-hrms` on `Hashnate/ERPnext_Master`:

```bash
bench get-app --branch worksight-hrms https://github.com/Hashnate/ERPnext_Master.git
bench --site <your-site> install-app worksight_hrms
bench --site <your-site> migrate
bench build --app worksight_hrms
bench --site <your-site> enable-scheduler
```

### Option B: Clone & Auto-Plug Script (Standalone Branch or Monorepo Clone)

Clone either the standalone `worksight-hrms` branch or the `ERPnext_Master` monorepo, then run `scripts/plug_into_erpnext.sh` from inside `worksight_hrms`:

```bash
# Zero-touch plug-in (auto-detects bench & site, installs app, migrates, builds JS, enables scheduler)
bash ./scripts/plug_into_erpnext.sh --site <your-site>

# Optional: plug in AND auto-connect WorkSight API + register live webhook + run initial sync
bash ./scripts/plug_into_erpnext.sh \
  --site <your-site> \
  --api-key "ws_live_..." \
  --public-url "https://your-erpnext-domain.com" \
  --register-webhook \
  --sync
```

You can also copy `.env.example` to `.env` (or set `worksight_*` keys in `sites/<your-site>/site_config.json`) before running `install-app`, `migrate`, or `plug_into_erpnext.sh` so `WorkSight Settings` is configured automatically on first boot.

### What Gets Plugged In Automatically

- **`after_install` & `after_migrate`** (`worksight_hrms.worksight_hrms.install`): Idempotently creates **Late Deduction** (`WSLD`) and **Overtime** (`WSOT`) Salary Components, binds **WorkSight Settings** defaults (`enabled`, `default_company`, `default_timezone`, Salary Components), and applies any `WORKSIGHT_*` env or `site_config.json` overrides without overwriting user-edited settings.
- **`Company.after_insert`**: If `worksight_hrms` is installed before ERPNext's Setup Wizard creates a `Company`, the first created `Company` is automatically bound as `default_company`.
- **Desk UI & Workspace**: Registers the **WorkSight HRMS** Workspace (`/app/worksight-hrms` or `/desk/worksight-hrms`), **WorkSight Settings** action buttons, and **Employee** form actions (`public/js/employee_worksight.js`).
- **Event & Scheduler Hooks**: Wires `Attendance`, `WorkSight Late Record`, and `WorkSight Overtime Record` document hooks plus hourly WorkSight API sync and daily payroll sync.
- **Verification**: Run `bench --site <your-site> execute worksight_hrms.worksight_hrms.install.verify_plugin_setup` anytime to inspect readiness.

## Configuration (`WorkSight Settings`)

1. Open **WorkSight HRMS** Workspace (`/desk/worksight-hrms`) or **WorkSight Settings** (`/desk/worksight-settings`).
2. Under **WorkSight API Connection**:
   - **WorkSight API Base URL**: `https://worksight.hashnate.com/api/v1` (HTTPS required)
   - **WorkSight API Key**: `ws_live_...`
   - **Default Company**: e.g. `Hashnate`
   - **Away Threshold (Minutes)**: `1` (used for `/timesheets`, `/presence/now`, and webhooks)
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
