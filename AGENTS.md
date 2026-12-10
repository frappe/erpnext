# ERPNext Agent Guide

ERPNext is an open source ERP built as a Frappe Framework app. It covers accounting, buying, selling, stock, manufacturing, subcontracting, assets, projects, CRM and support for companies of any size. Domain terms are in [GLOSSARY.md](GLOSSARY.md). Use those words in code, commits and PRs.

## Repository map

- `erpnext/<module>/`: one folder per module in `erpnext/modules.txt` (accounts, stock, buying, selling, manufacturing, subcontracting, assets, projects, ...).
- `erpnext/crm/` and `erpnext/support/`: will be removed in the next major version. Do not build new features on them.
- `erpnext/<module>/doctype/<doctype>/`: DocType JSON, Python controller, JS form script and tests.
- `erpnext/<module>/doctype/<doctype>/services/` and `erpnext/<module>/services/`: logic split out of large controllers. Search the whole tree for a function before you conclude it does not exist.
- `erpnext/controllers/`: shared transaction logic.
- `erpnext/<module>/report/`: script and query reports.
- `erpnext/patches/` + `erpnext/patches.txt`: data migrations, run on `bench migrate`.
- `erpnext/deprecation_dumpster.py`: deprecated functions, kept until their removal version.
- `erpnext/tests/utils.py`: `ERPNextTestSuite` and test helpers.

## Controller hierarchy

Transactions inherit shared behaviour. Change it at the lowest level that covers all callers:

`StatusUpdater` → `TransactionBase` → `AccountsController` → `StockController` → `SellingController` | `SubcontractingController` → `BuyingController`

- `controllers/taxes_and_totals.py`: item amounts, taxes, discounts, grand total. The JS twin is `public/js/controllers/taxes_and_totals.js`. Keep both in sync.
- `controllers/status_updater.py`: updates `per_billed`, `per_delivered`, `per_received` and status on source documents.
- `controllers/sales_and_purchase_return.py`: returns and credit/debit notes.
- `controllers/mapper.py` and `frappe.model.mapper.get_mapped_doc`: create one document from another (Sales Order → Delivery Note).

## Ledgers are the source of truth

- **General Ledger** (`GL Entry`): built in `accounts/general_ledger.py` from each controller's `get_gl_entries()`.
- **Payment Ledger** (`Payment Ledger Entry`): outstanding and reconciliation for receivable and payable accounts. See `erpnext/accounts/README.md`.
- **Stock Ledger** (`Stock Ledger Entry`): quantity and valuation per item and warehouse. Built in `stock/stock_ledger.py`. See `erpnext/stock/spec/README.md`.
- A back-dated stock transaction queues a **Repost Item Valuation**. It does not recalculate future entries inline. See `erpnext/stock/spec/reposting.md`.
- Never update ledger rows directly. Change the voucher, then cancel and amend it, or repost it.
- A wrong report is usually a wrong ledger. Find the voucher that wrote the bad row before you patch the report.

## Rules

- **Server first.** Put every validation and calculation in Python. The REST API, data import and background jobs all bypass JS. If JS has to compute a value, compute it on the server too.
- **Permissions.** Whitelisted methods check permissions (`frappe.has_permission`, `doc.check_permission`) before they read or write. `frappe.get_all` and `ignore_permissions=True` skip checks, so use them only when the caller has already been authorised.
- **Precision.** Round only final values, to the target field's precision: `flt(x / y, doc.precision("rate"))`, not `flt(flt(x, 2) / flt(y, 2), 2)`. Round every stored value and every value used in a comparison.
- **Databases.** ERPNext runs on MariaDB and PostgreSQL. MariaDB output is the reference: a change must not alter MariaDB's values, row count or row order. Prefer Query Builder (`frappe.qb`) to raw SQL.
- **No N+1 queries.** Fetch child or linked data in one query, not one query per row.
- **Use the framework.** Use Frappe APIs and hooks. Do not monkey-patch Frappe or override its CSS/JS. If Frappe lacks a feature, change Frappe first.

## Tests

- Test classes extend `ERPNextTestSuite` from `erpnext/tests/utils.py`. It rolls back after each test, so never commit, roll back or clean up in a test.
- Use `self.change_settings(...)` / `change_settings` to change settings temporarily.
- Add a test for Python behaviour changes: bug fixes with a reproducible scenario, new server logic, or changes to ledger values. Skip tests for JS, DocType JSON, labels and pure refactors.
- Run one targeted test: `bench --site <site> run-tests --module erpnext.stock.doctype.stock_entry.test_stock_entry --test test_name`. CI runs the full suite.

## Commits and PRs

- Target `develop`. Fixes reach `version-15-hotfix` and `version-16-hotfix` through backport labels on the PR. Mergify opens the backports.
- Conventional commits (`commitlint.config.js`): `fix(stock): ...`, `feat(accounts): ...`, `test: ...`, `refactor: ...`.
- Rebase on `develop`. Do not merge it into a PR branch: a merge commit makes Mergify skip backports.
- Pre-commit runs ruff (line length 110), ruff-format, prettier, eslint and a Postgres compatibility check.
- PR description: the problem, the fix, and numbered steps to reproduce.
- Add a patch only when existing data must change. List it in `patches.txt`.
