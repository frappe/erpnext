# Local Testing & Setup Guide (`worksight_hrms`)

Use this guide when sharing `worksight_hrms` with another developer or QA tester to run and test everything locally.

---

## Option 1: Quick Offline Unit Tests (No ERPNext Bench Required)

Requires only **Python 3.10+** (runs against the built-in in-memory Frappe stub):

```bash
cd worksight_hrms
python -m unittest discover -s worksight_hrms/tests -v
```

This tests HMAC/Bearer webhook security, payload timezone normalization, deduplication, late/overtime calculation, and Attendance → Late/Overtime → Additional Salary sync.

---

## Option 2: Full Local ERPNext + HRMS Bench Setup

### Prerequisites
- A working local **Frappe Bench** (v15 or v16) with `erpnext` and `hrms` installed on a site (e.g. `test.localhost` running at `http://localhost:8000`).

### Install `worksight_hrms`
From your Frappe Bench folder:

- **If using the shared `.zip` file** (extract it first, e.g. to `/path/to/worksight_hrms`):
  ```bash
  bench get-app --soft-link /path/to/worksight_hrms
  bench --site test.localhost install-app worksight_hrms
  bench --site test.localhost migrate
  bench start
  ```
- **Or directly from GitHub**:
  ```bash
  bench get-app https://github.com/AfhamSathath/worksight_hrms --branch main
  bench --site test.localhost install-app worksight_hrms
  bench --site test.localhost migrate
  bench start
  ```

---

## Option 3: Test All Flows Locally With Dummy Data (No Camera / API Key Needed)

1. **Seed Dummy Shifts, Employees, Late/OT, Additional Salary, Payroll Entry & Salary Slips** (from `worksight_hrms/`):
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\seed_dummy_payroll_pages.ps1 -BaseUrl "http://localhost:8000"
   ```
   *(Run with `-Cleanup` later to remove only the seeded dummy records without touching real data.)*

2. **Configure Webhook Secret for Local Webhook Simulation**:
   - Open `http://localhost:8000/desk/worksight-settings` (or `/app/worksight-settings`).
   - Ensure **Enabled** is checked.
   - Set **Webhook Secret** to `worksight-local-test-secret` (or any secret you pass to `-WebhookSecret`), set **Default Office Timezone** to `Asia/Colombo`, and **Save**.

3. **Simulate Real-Time WorkSight Webhook Punches Locally**:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\test_local_webhook.ps1 -BaseUrl "http://localhost:8000" -EmployeeCode "WS-DUMMY-101" -WebhookSecret "worksight-local-test-secret"
   ```

4. **Verify Every Screen in Local Browser**:
   - `http://localhost:8000/desk/worksight-checkin-log` → Incoming `employee.arrived` & `employee.went_away` events
   - `http://localhost:8000/desk/employee-checkin` → Created `IN` / `OUT` punches
   - `http://localhost:8000/desk/attendance` → Auto-attendance / working hours
   - `http://localhost:8000/desk/worksight-late-record` & `/desk/worksight-overtime-record` → Late & Overtime calculations
   - `http://localhost:8000/desk/additional-salary` → Payroll deduction & earning inputs
   - `http://localhost:8000/desk/payroll-entry` & `/desk/salary-slip` → Final salary slip lines

---

## Option 4: Optional Test Against Real WorkSight API Locally

If the tester also has a `ws_live_...` WorkSight API key:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\connect_real_worksight.ps1
```
