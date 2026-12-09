# Finding a valuation bug in the code

A repost values the stock ledger again with the ERPNext code. A difference that stays after a completed repost can come from the code. But other causes are more frequent, so check them first in steps 1 and 2. When the code makes the difference, one of these two parts is wrong:
- The stock ledger code, which writes the values. Start in `erpnext/stock/stock_ledger.py`, `erpnext/stock/valuation.py`, `erpnext/stock/serial_batch_bundle.py` and the code of the voucher that sets the incoming rate.
- The replay of the report, which gives the expected values. It is in `erpnext/stock/expected_valuation.py`.

## 1. Confirm that a repost covered the difference

1. Find the Repost Item Valuation records of the item and warehouse. The last one must be `Completed` or `Skipped`. `Skipped` means that another repost covered this item and warehouse from the same date or earlier. It does not count if a repost of the same item is `Failed`. If the last one is `Queued` or `In Progress`, tell the user to wait for it, and stop. If it is `Failed`, load `stock-repost-failure.md` of this skill.
2. Run the report for the item and warehouse with show "All Differences".
3. If all differences are before the posting date of the repost, the repost did not cover them. Make a repost from the first difference with `stock-valuation-fix.md` of this skill, and stop here.
4. Count the reposts of the item and warehouse that are `Completed` or `Skipped` and start on or before the first difference. If there is only one, make one more repost from the first difference with `stock-valuation-fix.md`, and stop here. A repost can miss entries that are made, cancelled or renamed while it runs. Do not make a third one.

A new transaction of the same kind that makes the same difference is also a sign of a code bug.

## 2. Rule out the other causes

These causes are much more frequent than a new bug. If one of them applies, tell the user what to do, and do not draft an issue.

1. **An old release.** Compare the erpnext version with the latest release of the same major version at https://github.com/frappe/erpnext/releases. If the site is behind, the fix can already be released. Tell the user to update, and then to repost.
2. **Custom code.** Read the installed apps and their versions from the `installed_applications` of Installed Applications. For each app that is not frappe or erpnext, read its `hooks.py`. Look for `override_doctype_class`, `doc_events` and `override_whitelisted_methods` on Stock Ledger Entry and the stock vouchers. Also read the enabled Server Scripts whose `reference_doctype` is Stock Ledger Entry or a stock voucher. Code that calls `frappe.db.commit()` in a stock transaction, or that changes Stock Ledger Entries with SQL, can make differences.
3. **Precision.** Read the Property Setters with `property` "precision" on Stock Ledger Entry and the stock vouchers, and `float_precision` and `currency_precision` of System Settings. A changed precision on core fields, or a lower system precision, is not supported.
4. **Negative stock.** Read the Version records of Stock Settings for changes of `allow_negative_stock`, and `allow_negative_stock` of the Item. Negative stock that was allowed for a time is a frequent cause.
5. **The kind of repost.** If the first difference is on a return, make one repost with Based On "Transaction" for that voucher. If it is on a Purchase Receipt, or a Purchase Invoice with Update Stock, make that repost with Recalculate Valuation Rate on. `make_repost_entries` does neither. Make the Repost Item Valuation with create and submit it with run_action, both with the approval of the user.

## 3. Collect the facts

- The entry at the first difference and the entry before it: `voucher_type`, `voucher_no`, `posting_date`, `actual_qty`, `qty_after_transaction`, `incoming_rate`, `valuation_rate`, `stock_value`, `stock_value_difference`, and from the report the expected values and `expected_basis`.
- The item: `valuation_method` (if empty, the one in Stock Settings), `has_batch_no`, `has_serial_no`. For a batch, `use_batchwise_valuation` of the Batch.
- The voucher: for a Stock Entry, `purpose`. For a return, `is_return` and `return_against`.
- Stock Settings: `valuation_method` and `allow_negative_stock`.
- The versions: read `__version__` in `erpnext/__init__.py` and `frappe/__init__.py`. Also the other installed apps and their versions from step 2.

## 4. Find the code

1. Work out the right value by hand from the valuation method and the numbers of step 3. For a receipt, it is the qty times the incoming rate. For an issue under FIFO or LIFO, it comes from the queue layers. Under Moving Average, it is the qty times the rate before the entry.
2. The part whose value is not the hand value is wrong: the stock ledger, or the replay. Say which one.
3. Use `expected_basis` to find the branch of the replay that gave the expected value. Read it.
4. Find the code in the stock ledger that sets the same value for this kind of entry. Read it.
5. Give the file, the function and the line that makes the wrong value, and why. If the code does not show it clearly, say that it is a guess.

Do not change the code.

## 5. Look for a known issue

Search the web for an open issue, for example `site:github.com/frappe/erpnext/issues valuation rate <voucher type> <valuation method>`. Link the issues that match. If the search fails, continue.

## 6. Draft the issue

Write the issue text for the user. Do not post it.

- **Title:** one line with the voucher type, the valuation method and the wrong value.
- **What happens:** the actual and expected values, with the numbers.
- **Steps to reproduce:** numbered, one action per step, with the settings, quantities and rates that make the difference.
- **Versions:** frappe and erpnext. Say if other apps are installed, and if one of them changes stock code.
- **Where the code looks wrong:** the result of section 4.

Do not put company, customer, supplier, item, warehouse or custom app names in the draft. Call them Item A, Warehouse A, and so on. Leave out amounts that the steps do not need.

Tell the user to check the draft for private data before posting it. They can report it at https://github.com/frappe/erpnext/issues/new, or to Frappe support if they have a support plan.

## 7. Until the bug is fixed

- If the replay is wrong, the stock ledger is correct. Nothing in the data needs a fix.
- If the stock ledger code is wrong, an Adjustment Entry can set the stock right on a date. New transactions of the same kind can make the difference again.
