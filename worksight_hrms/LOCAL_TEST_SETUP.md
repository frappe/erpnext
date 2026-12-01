# Local Testing & Complete Data Setup Guide (`worksight_hrms`)

Use this guide when sharing `worksight_hrms_local_share.zip` with another developer or QA tester so they can install the app, load **all existing data records**, and test every screen locally without missing anything.

---

## What Is Included in This Share Package

- `worksight_hrms/` — Full Frappe custom app (DocTypes, webhook API, WorkSight API v1 client, Late/OT calculators, payroll sync, Desk JS).
- `local_test_data/erpnext_worksight_snapshot.json` — **Portable sanitized JSON snapshot** of all local records (works across Frappe/ERPNext v15, v16, and v17-dev):
  - **1** Company (`Hashnate`, `LKR`) + **1** Holiday List (`WS 2026 Holiday List`) + **6** Designations
  - **18** Departments + **4** Shift Types (`Standard Working Hours` + 3 Dummy shifts)
  - **12** Employees (`9` synced WorkSight employees + `3` dummy payroll employees `WS-DUMMY-101`..`103`)
  - **7** Salary Components, **2** Salary Structures, **3** Salary Structure Assignments
  - **61** Employee Checkins & **61** WorkSight Checkin Logs (`Processed`)
  - **60** WorkSight Daily Timesheets & **40** Attendance records
  - **14** WorkSight Late Records
  - **4** Additional Salaries, **3** Payroll Entries, **3** Salary Slips
  - Sanitized **WorkSight Settings** (`enabled = 1`, `webhook_secret = "worksight-local-test-secret"`, live API key & polling disabled for safe offline testing)
- `local_test_data/erpnext_worksight_sanitized.sql.gz` — **Full MariaDB database backup** (sanitized of live `ws_live_...` API keys and `whsec_...` production secrets).
- `scripts/setup_local_bench.sh` — One-command Linux/WSL/macOS installer + data loader (`import-json` or `db-restore`).
- `scripts/test_local_webhook.py` & `scripts/test_local_webhook.ps1` — Cross-platform & PowerShell HMAC webhook simulators.
- `scripts/seed_dummy_payroll_pages.ps1` — Optional dummy-only seeding/cleanup script.

---

## Option 1: Quick Offline Unit Tests (No ERPNext Bench Required)

Requires only **Python 3.10+** (runs against the built-in in-memory Frappe stub):

```bash
cd worksight_hrms
python3 -m unittest discover -s worksight_hrms/tests -v
```

This verifies HMAC/Bearer webhook security, payload timezone normalization, deduplication, late/overtime calculation, Attendance → Late/Overtime → Additional Salary sync, and snapshot import/sanitization.

---

## Option 2: Full Local ERPNext + HRMS Setup (With All Data Records)

### Prerequisites
- A local **Frappe Bench** (on Linux, WSL2, or macOS) with `frappe`, `erpnext`, and `hrms` installed on a site (e.g. `test.localhost` running at `http://localhost:8000`).
- Extract `worksight_hrms_local_share.zip` (e.g. to `/path/to/worksight_hrms`).

### One-Command Setup (Recommended)

Run from inside the extracted `worksight_hrms` directory:

- **Method A — Portable JSON Import (Recommended; works on v15, v16, and v17-dev without overwriting your site DB):**
  ```bash
  bash ./scripts/setup_local_bench.sh \
    --bench-dir ~/frappe-bench \
    --site test.localhost \
    --mode import-json
  ```
  *(Optional: pass `--company "Your Existing Company"` if you want all employees/departments/payroll records mapped into an already-configured Company instead of creating `Hashnate`.)*

- **Method B — Exact Full Database Restore (100% clone of the source bench DB):**
  ```bash
  bash ./scripts/setup_local_bench.sh \
    --bench-dir ~/frappe-bench \
    --site test.localhost \
    --mode db-restore \
    --admin-password admin
  ```
  *(Best when your bench matches Frappe/ERPNext `develop`/v17. Sets `Administrator` password to `admin` and resets `webhook_secret` to `worksight-local-test-secret` using your site's own `encryption_key`.)*

### Manual Step-by-Step Alternative

If you prefer running each bench command yourself:

1. **Initialize git metadata** (required by `bench get-app --soft-link` when installing from an extracted zip):
   ```bash
   cd /path/to/worksight_hrms
   git init && git add -A && git commit -m "worksight_hrms local share"
   ```
2. **Install the app in your bench & site**:
   ```bash
   cd ~/frappe-bench
   bench get-app --soft-link /path/to/worksight_hrms
   bench --site test.localhost install-app worksight_hrms
   bench --site test.localhost migrate
   ```
3. **Load all data records**:
   - **Portable JSON import:**
     ```bash
     bench --site test.localhost execute worksight_hrms.worksight_hrms.services.local_snapshot.import_snapshot \
       --kwargs '{"snapshot_path": "/path/to/worksight_hrms/local_test_data/erpnext_worksight_snapshot.json"}'
     ```
   - **Or full DB restore + local secret configuration:**
     ```bash
     bench --site test.localhost restore /path/to/worksight_hrms/local_test_data/erpnext_worksight_sanitized.sql.gz
     bench --site test.localhost migrate
     bench --site test.localhost set-admin-password admin
     bench --site test.localhost execute worksight_hrms.worksight_hrms.services.local_snapshot.configure_local_test_defaults \
       --kwargs '{"webhook_secret": "worksight-local-test-secret"}'
     ```
4. **Start the local server**:
   ```bash
   bench start
   ```

---

## Option 3: Dummy-Only Data Seeding (If You Only Want the 3 Dummy Employees)

If you chose `--mode app-only` and only want the 3 synthetic payroll test employees (`WS-DUMMY-101`..`103`) without the `Hashnate` sample records:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\seed_dummy_payroll_pages.ps1 -BaseUrl "http://localhost:8000"
```
*(Run with `-Cleanup` later to remove only the seeded dummy records without touching other data.)*

---

## Option 4: Simulate Real-Time WorkSight Webhook Punches Locally

Both `Method A` and `Method B` configure `WorkSight Settings` with `Webhook Secret = worksight-local-test-secret` and `Default Office Timezone = Asia/Colombo`.

- **Linux / WSL / macOS / Windows (Python):**
  ```bash
  python3 ./scripts/test_local_webhook.py \
    --base-url http://localhost:8000 \
    --employee-code WS-DUMMY-101 \
    --webhook-secret worksight-local-test-secret
  ```
- **Windows PowerShell:**
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\scripts\test_local_webhook.ps1 `
    -BaseUrl "http://localhost:8000" `
    -EmployeeCode "WS-DUMMY-101" `
    -WebhookSecret "worksight-local-test-secret"
  ```

---

## Verification Checklist (What You Should See in Desk)

Open `http://localhost:8000` (login as `Administrator`) and check:
1. `/desk/worksight-settings` → `Enabled` checked, `Default Company = Hashnate`, `Default Office Timezone = Asia/Colombo`, `Enable Hourly WorkSight API Sync` unchecked (safe offline mode).
2. `/desk/shift-type` → **4** shifts (`Standard Working Hours`, `Dummy Day Shift`, `Dummy Morning Support Shift`, `Dummy Night Operations Shift`).
3. `/desk/employee` → **12** active employees (`HR-EMP-00001`..`HR-EMP-00012`).
4. `/desk/worksight-checkin-log` → **61+** processed incoming events (`+2` after running `test_local_webhook`).
5. `/desk/employee-checkin` → **61+** `IN`/`OUT` punches.
6. `/desk/worksight-daily-timesheet` → **60** inside/away office timesheets.
7. `/desk/attendance` → **40** attendance records.
8. `/desk/worksight-late-record` & `/desk/worksight-overtime-record` → **14** late records (plus any newly generated records).
9. `/desk/additional-salary` → **4** payroll deduction/earning records.
10. `/desk/payroll-entry` & `/desk/salary-slip` → **3** Payroll Entries and **3** submitted Salary Slips.

*(Note: on Frappe v15, replace `/desk/` with `/app/` in the URLs above.)*

---

## Option 5: Optional Test Against Real WorkSight API Locally

If the tester also has a real `ws_live_...` WorkSight API key:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\connect_real_worksight.ps1
```
