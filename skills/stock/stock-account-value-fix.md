# Fixing the stock value against the stock accounts

When perpetual inventory is on, each stock transaction posts GL entries to the stock account of its warehouse. The Stock and Account Value Comparison report compares, for each voucher, the change in stock value in the stock ledger with the change in the stock accounts in the GL. It works only when perpetual inventory is on for the company.

The GL entries of a stock voucher are made from its stock ledger. Fix the stock ledger first with `stock-valuation-fix.md` of this skill.

## 1. Find the differences

Run the report with run_report:

```json
{
	"report_name": "Stock and Account Value Comparison",
	"filters": {"company": "<company>", "as_on_date": "<today>"},
	"limit": 500
}
```

- Add `from_date` or `account` only when the user asks for them.
- If there are no rows, say that the stock accounts match the stock ledger, and stop.

| Field | Meaning |
| --- | --- |
| `ledger_type` | `Stock Ledger Entry`: a voucher with stock ledger entries. `GL Entry`: a voucher that posted to a stock account and has no stock ledger entries. |
| `voucher_type`, `voucher_no`, `posting_date` | The voucher. |
| `stock_value` | The change in stock value of the voucher in the stock ledger. |
| `account_value` | The change in the stock accounts of the voucher in the GL. |
| `difference_value` | `stock_value` minus `account_value`. |

## 2. Find the cause

Show one table of the rows. Then read the GL Entries of each voucher with read_records, with `is_cancelled` 0, and find the cause.

| Cause | How to see it |
| --- | --- |
| A Journal Entry or another voucher with no stock posted to a stock account. Or the account became Account Type "Stock" after the voucher was posted. | `ledger_type` is `GL Entry`. |
| The warehouse had no account, or its account changed after the voucher. | The stock account in the GL is not the account of the warehouse now. A warehouse with no `account` uses the account of the nearest parent warehouse that has one, else the Default Inventory Account of the company. |
| A stock account is the Difference Account of a Stock Entry or a Stock Reconciliation. | The `expense_account` of its rows has Account Type "Stock". |
| The two warehouses of a transfer use the same stock account. | Read the account of each warehouse. |
| Perpetual inventory was off for a time. | Stock vouchers of that time have no GL entries on stock accounts. Their `account_value` is 0. |
| A repost kept the old GL entries. | The cost center of the GL entries is not the one that the voucher gives now. A repost makes the GL entries of a voucher again only when they do not match. It does not compare the amounts of a row whose cost center is different, so it keeps the old row. |

## 3. Fix

Tell the user the cause and the fix of each row. Do not change the accounts, the warehouses or the settings yourself.

| Cause | Fix |
| --- | --- |
| The stock ledger is wrong. | Fix it with `stock-valuation-fix.md` of this skill. The repost also makes the GL entries again. |
| The warehouse account was wrong, and the user corrected it. | A GL repost of the vouchers. It makes their GL entries again with the accounts of today. |
| A stock account is the Difference Account of a voucher. | The voucher must be corrected. The user can cancel and amend it. |
| A voucher with no stock posted to a stock account. | A GL repost cannot change it. Show it to the user. The accountant of the user decides to cancel it or to reverse it. |
| A repost kept the old GL entries. | A GL repost keeps them too. Show the voucher and the cost centers. The accountant of the user decides the fix. |
| Only the GL is wrong, and a Period Closing Voucher or a closed Accounting Period blocks the GL repost. | A Journal Entry in the open period, between the stock account and an account that the user names. This is the only case for a Journal Entry. |

### GL repost

A GL repost makes the GL entries of a voucher again from its stock ledger. It does not change the stock ledger.

1. Tell the user that the GL entries of these vouchers are made again on their own posting dates. That changes the stock and expense accounts in those months. Ask the user to confirm.
2. Call `erpnext.stock.report.stock_and_account_value_comparison.stock_and_account_value_comparison.create_gl_reposting_entries` with `company` and `rows`, a list of `{"voucher_type": ..., "voucher_no": ...}`. It needs the Accounts Manager role. It refuses vouchers in a period closed by a Period Closing Voucher or a closed Accounting Period.
3. Read the Repost Item Valuation records of these vouchers with `repost_only_accounting_ledgers` 1. Start them and check them as in steps 3 to 6 of section 4a in `stock-valuation-fix.md`.
4. When they are `Completed` or `Skipped`, run the report again. Confirm that the rows are gone.

### Journal Entry

Make a draft Journal Entry only when the user asks. Make it with create, and do not submit it.
