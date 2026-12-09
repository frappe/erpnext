---
name: stock-valuation-fix
description: Find and fix wrong stock valuation in ERPNext with the Stock Valuation Comparison report, by a repost or a draft Adjustment Entry. Use when the user asks to audit, check or fix stock valuation, valuation rate, stock value, balance qty or stock ledger differences, or to repost or adjust stock values.
---

# Fixing stock valuation

The Stock Valuation Comparison report replays the stock ledger of each item and warehouse with the ERPNext valuation rules. It compares each Stock Ledger Entry with the replay. A row is an entry whose values are not what the replay expects.

There are two fixes. Both start from the first difference of an item and warehouse.

| Fix | What it does | Use it when |
| --- | --- | --- |
| Repost | A Repost Item Valuation rewrites the stock ledger and its GL entries from the first difference onward. | The default. The difference is in the current fiscal year. |
| Adjustment Entry | A draft Stock Reconciliation with purpose "Adjustment Entry" sets the stock right on a later date. The ledger before that date keeps its values. | The difference is in a past fiscal year that must not change, or the repost cannot be made, for example in a closed accounting period. |

Never fix stock valuation with a Journal Entry. A Journal Entry does not change the stock ledger, and the next repost counts the difference twice.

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
- If there are no rows, the ledger is correct. Say so and stop.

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
- `pending_repost`: a repost that is already queued. Leave this item and warehouse out.
- `is_past_fiscal_year` and `fiscal_year`: the repost changes a past fiscal year.

Show the plan, one line for each item and warehouse, with the fix and the start date.
- If a row is in a past fiscal year, ask the user to choose a repost or an Adjustment Entry. Do not choose for the user.
- Otherwise propose a repost.

## 4a. Repost

1. Call `make_repost_entries` with `company` and `stock_ledger_entries`. It makes and submits one Repost Item Valuation for each item and warehouse.
2. Link each `created` repost. Give the reason of each `not_created` row, and offer an Adjustment Entry for it.
3. Call `erpnext.stock.doctype.repost_item_valuation.repost_item_valuation.execute_repost_item_valuation` with no arguments. It starts the reposts now. If it returns false, tell the user that the reposts start in the time slot of the Stock Reposting Settings, and stop.
4. Read the `status` of each Repost Item Valuation with read_records. Read again until no status is `Queued` or `In Progress`.
5. `Skipped` is not an error. It means that another repost did the work for this item and warehouse, so this one had nothing left to do. That repost lists it in `items_to_be_repost`.
6. If a status is `Failed`, show its `error_log` and stop.
7. Run the report again with the same filters. Confirm that the fixed items and warehouses have no rows.

## 4b. Adjustment Entry

1. Ask for the adjustment date. It must be after each difference. Propose today, at 00:00:00.
2. Call `make_adjustment_entry` with `company`, `stock_ledger_entries`, `posting_date` and `posting_time`. Give `expense_account` only if the user names one. The default is the Stock Adjustment Account of the company.
3. Link the draft Stock Reconciliation in `adjustment_entry`. Give the reason of each `not_adjusted` row. These rows need a repost.
4. Tell the user to check the draft and submit it. After the submit, no stock transaction of these items and warehouses can be posted before its date.
5. Do not submit the draft unless the user asks.
6. After the submit, run the report again. Confirm that the items and warehouses have no rows.
