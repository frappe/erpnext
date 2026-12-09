# Finding a valuation bug in the code

A repost values the stock ledger again with the ERPNext code. If the Stock Valuation Comparison report still shows a difference after a completed repost, the data is not the cause. The code makes the difference, and one of these two parts is wrong:
- The stock ledger code, which writes the values. Start in `erpnext/stock/stock_ledger.py`, `erpnext/stock/valuation.py`, `erpnext/stock/serial_batch_bundle.py` and the code of the voucher that sets the incoming rate.
- The replay of the report, which gives the expected values. It is in `erpnext/stock/expected_valuation.py`.

Do not repost again. The same code gives the same values.

## 1. Confirm that the code makes the difference

1. Find the Repost Item Valuation of the item and warehouse. Its status must be `Completed`. A `Skipped` repost counts when a `Completed` repost lists it in `items_to_be_repost`.
2. Run the report for the item and warehouse with show "All Differences".
3. If a difference is on or after the posting date of the repost, the code made it.
4. If all differences are before that date, the repost did not cover them. Make a repost from the first difference instead.

A new transaction of the same kind that makes the same difference is also a sign of a code bug.

## 2. Collect the facts

- The entry at the first difference and the entry before it: `voucher_type`, `voucher_no`, `posting_date`, `actual_qty`, `qty_after_transaction`, `incoming_rate`, `valuation_rate`, `stock_value`, `stock_value_difference`, and from the report the expected values and `expected_basis`.
- The item: `valuation_method` (if empty, the one in Stock Settings), `has_batch_no`, `has_serial_no`. For a batch, `use_batchwise_valuation` of the Batch.
- The voucher: for a Stock Entry, `purpose`. For a return, `is_return` and `return_against`.
- Stock Settings: `valuation_method` and `allow_negative_stock`.
- The versions: read `__version__` in `erpnext/__init__.py` and `frappe/__init__.py`.

## 3. Find the code

1. Work out the right value by hand from the valuation method and the numbers of step 2. For a receipt, it is the qty times the incoming rate. For an issue under FIFO or LIFO, it comes from the queue layers. Under Moving Average, it is the qty times the rate before the entry.
2. The part whose value is not the hand value is wrong: the stock ledger, or the replay. Say which one.
3. Use `expected_basis` to find the branch of the replay that gave the expected value. Read it.
4. Find the code in the stock ledger that sets the same value for this kind of entry. Read it.
5. Give the file, the function and the line that makes the wrong value, and why. If the code does not show it clearly, say that it is a guess.

Do not change the code.

## 4. Look for a known issue

Search the web for an open issue, for example `site:github.com/frappe/erpnext/issues valuation rate <voucher type> <valuation method>`. Link the issues that match. If the search fails, continue.

## 5. Draft the issue

Write the issue text for the user. Do not post it.

- **Title:** one line with the voucher type, the valuation method and the wrong value.
- **What happens:** the actual and expected values, with the numbers.
- **Steps to reproduce:** numbered, one action per step, with the settings, quantities and rates that make the difference.
- **Versions:** frappe and erpnext.
- **Where the code looks wrong:** the result of section 3.

Do not put company, customer, supplier, item or warehouse names in the draft. Call them Item A, Warehouse A, and so on. Leave out amounts that the steps do not need.

Tell the user to check the draft for private data before posting it. They can report it at https://github.com/frappe/erpnext/issues/new, or to Frappe support if they have a support plan.

## 6. Until the bug is fixed

- If the replay is wrong, the stock ledger is correct. Nothing in the data needs a fix.
- If the stock ledger code is wrong, an Adjustment Entry can set the stock right on a date. New transactions of the same kind can make the difference again.
