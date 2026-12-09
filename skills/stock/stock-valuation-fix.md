# Fixing stock valuation

The Stock Valuation Comparison report replays the stock ledger of each item and warehouse with the ERPNext valuation rules. It compares each Stock Ledger Entry with the replay. A row is an entry whose values are not what the replay expects.

The report does not check these. Do not tell the user that they are correct:
- The GL. Step 5 checks it.
- A rate that a user typed wrong, when the ledger values the later entries correctly from it. Step 6 is for this case.
- The qty and value in the Bin. The Recalculate Values button of a Bin sets them again from the stock ledger.
- The data of Serial and Batch Bundles. Use the Incorrect Serial and Batch Bundle report.
- A missing Stock Ledger Entry, or an entry that is not cancelled when its voucher is cancelled. The Stock Ledger Invariant Check report shows the ledger of one item and warehouse, entry by entry.

There are two fixes. Both start from the first difference of an item and warehouse.

| Fix | What it does | Use it when |
| --- | --- | --- |
| Repost | A Repost Item Valuation values the stock ledger again from the first difference onward. It also makes the GL entries of the vouchers that it changes again, when they do not match. | The default. The difference is in the current fiscal year, and no closed period blocks the repost. |
| Adjustment Entry | A draft Stock Reconciliation with purpose "Adjustment Entry" sets the stock right on a later date. The stock ledger and the GL before that date keep their values. | The difference is in a past fiscal year that must not change, or a closed period blocks the repost. |

Never fix a wrong stock ledger value with a Journal Entry. A Journal Entry does not change the stock ledger, and the next repost counts the difference twice. A Journal Entry can fix only a GL that is wrong when the stock ledger is right. `stock-account-value-fix.md` of this skill covers that case.

The methods below are in `erpnext.stock.report.stock_valuation_comparison.stock_valuation_comparison`. Call them with call_api.

## 1. Find the differences

Run the report with run_report:

```json
{
	"report_name": "Stock Valuation Comparison",
	"filters": {"company": "<company>", "show": "First Difference per Item-Warehouse"},
	"limit": 500
}
```

- If the user did not give the company and the site has more than one, ask for it.
- Add `item_code`, `warehouse`, `item_group`, `from_date` or `to_date` only when the user asks for them.
- Keep `show_adjusted_differences` off. An Adjustment Entry already settled the differences before it.
- If there are no rows, say that the stock ledger matches the replay. Do not say that the stock valuation is correct. Go to step 5. If the user says that a value is still wrong, go to step 6.

Each row is the first wrong entry of one item and warehouse.

| Field | Meaning |
| --- | --- |
| `stock_ledger_entry` | The entry to give to the fix methods. |
| `voucher_type`, `voucher_no`, `posting_date` | The transaction that made the entry. |
| `qty_difference` | Balance qty minus the expected balance qty. |
| `stock_value_difference_difference` | Change in stock value minus the expected change. |
| `valuation_rate_difference` | Valuation rate minus the expected rate. |
| `stock_value_difference_in_balance` | Balance stock value minus the expected balance value. |
| `expected_basis` | How the replay got the expected values. |
| `pending_repost` | A repost that is already queued for this item and warehouse. |

## 2. Explain the differences

Show one table with the item, warehouse, voucher, posting date, and each difference that is not zero. Show the actual and the expected value of each difference.

Under the table, give the cause of each row in one sentence. Use `expected_basis` and the differences. For example:
- The voucher issued stock at a rate that the FIFO queue does not give.
- The balance qty does not add up from the qty changes.

## 3. Preview the fix

Call `get_repost_preview` with `company` and `stock_ledger_entries`, the list of `stock_ledger_entry` values. It runs without approval. Each row gives:
- `posting_date`: the date the repost starts from.
- `pending_repost`: a repost that is already queued or running for this item and warehouse. Leave this item and warehouse out.
- `blocked_reason`: why a repost would be refused, for example a closed Accounting Period, the Accounts Frozen Till Date of the company, a Period Closing Voucher or a Stock Closing Entry.
- `is_past_fiscal_year` and `fiscal_year`: the repost changes a past fiscal year.

Before you show the plan:
1. Read the `status` and `modified` of each `pending_repost` with read_records. If one is `Queued` or `In Progress` and was not changed for more than one day, tell the user that it looks stuck. Load `stock-repost-failure.md` of this skill for it.
2. Count the Repost Item Valuation records of the company with `docstatus` 1 and status `Queued` or `In Progress`. If there are more than 100, tell the user the count, and that the new reposts can take hours to finish.

Show the plan, one line for each item and warehouse, with the fix and the start date.
- If a row has a `blocked_reason`, give it. Offer an Adjustment Entry. Or the user can reopen the period, repost, and close the period again. Do not reopen a period yourself.
- If a row is in a past fiscal year, ask the user to choose a repost or an Adjustment Entry. Do not choose for the user.
- Otherwise propose a repost.

Under the plan, tell the user what a repost changes. It values again each later entry of these items and warehouses, and of the items and warehouses that get their value from them, for example the finished goods of a manufacture. It also makes the GL entries of these vouchers again. So the cost of goods sold and the stock balances can change in months that the user already filed or audited. Ask the user to confirm.

## 4a. Repost

1. Call `make_repost_entries` with `company` and `stock_ledger_entries`. It makes and submits one Repost Item Valuation for each item and warehouse.
2. Link each `created` repost. Give the reason of each `not_created` row, and offer an Adjustment Entry for it.
3. Call `erpnext.stock.doctype.repost_item_valuation.repost_item_valuation.execute_repost_item_valuation` with no arguments. It starts the reposts now. If it returns false, tell the user that the reposts start in the time slot of the Stock Reposting Settings, and stop.
4. Read the `status` of each Repost Item Valuation with read_records. While a status is `Queued` or `In Progress`, read again, at most 5 times. If a repost is still `Queued` or `In Progress` after that, stop. Tell the user that the reposts run in the background, and to ask you later to check them and run the report again.
5. `Skipped` is not an error. Another repost covered this item and warehouse from the same date or earlier, so this one had nothing left to do. That can be a repost that merged it and lists it in `items_to_be_repost`, a repost of the same item and warehouse from an earlier date, or a repost of another item whose walk reached this item and warehouse.
6. If a status is `Failed`, load `stock-repost-failure.md` of this skill and follow it.
7. When each repost is `Completed` or `Skipped`, run the report again with the same filters. Confirm that the fixed items and warehouses have no rows. Then go to step 5.
8. If a reposted item and warehouse still has a difference, load `stock-valuation-bug-report.md` of this skill and follow it. It checks the other causes before it calls the difference a bug.

## 4b. Adjustment Entry

1. Ask for the adjustment date. It must be after each difference. Propose today, at 00:00:00.
2. Call `make_adjustment_entry` with `company`, `stock_ledger_entries`, `posting_date` and `posting_time`. Give `expense_account` only if the user names one. The default is the Stock Adjustment Account of the company.
3. Link the draft Stock Reconciliation in `adjustment_entry`. Give the reason of each `not_adjusted` row. These rows need a repost.
4. Tell the user to check the draft and submit it. After the submit, no stock transaction of these items and warehouses can be posted before its date.
5. Do not submit the draft unless the user asks.
6. If the submit fails, show the message. For a batch item, a later entry can take more of a batch than the Adjustment Entry leaves. Then offer a later adjustment date, or a repost.
7. After the submit, run the report again. Confirm that the items and warehouses have no rows. Then go to step 5.

## 5. Check the GL

Read `enable_perpetual_inventory` of the Company. If it is on, load `stock-account-value-fix.md` of this skill and follow it before you tell the user that the stock valuation is fixed. If it is off, stock transactions post no stock GL entries, and there is nothing to check.

## 6. The ledger matches, but a value is wrong

The report finds entries that the ledger did not value by its own rules. It does not find a wrong rate that went into the ledger, when the ledger values the later entries correctly from it. For example:
- A user typed a wrong valuation rate in a Stock Reconciliation or a receipt.
- The item was in negative stock, and the stock that came in later had a different rate.
- A return has no link to the row that it returns, so it did not get the rate of that row.
- The qty is zero, but a stock value is left.

1. Ask for the item, the warehouse and the value that the user expects.
2. Read the Stock Ledger Entries of the item and warehouse with read_records, with `is_cancelled` 0, in the order of `posting_datetime` and `creation`. Find the first entry where `valuation_rate` or `stock_value` moves away from what the user expects. Give its voucher and the cause.
3. Offer a draft Stock Reconciliation with purpose "Stock Reconciliation", on the date and with the qty and valuation rate that the user gives. For a batch or serial item, ask for them for each batch or serial no. Make it with create. Do not submit it. `make_adjustment_entry` cannot make it, because it takes only the rows of the report.
