# Repost failures, stuck reposts and long queues

## 1. Find the reposts

Read the Repost Item Valuation records of the company with read_records, with `docstatus` 1 and status `Failed`, `Queued` or `In Progress`. Read `name`, `status`, `based_on`, `voucher_type`, `voucher_no`, `item_code`, `warehouse`, `posting_date`, `creation` and `modified`. Read `error_log` only for the reposts that you check, because it is long.

- Count the reposts that are `Queued` or `In Progress`, and tell the user.
- A repost is stuck when it is `Queued` or `In Progress` and was not changed for more than one day. Go to step 4.
- For a `Failed` repost, go to step 2.

## 2. Read the error

The `error_log` has the message and the traceback. Find the message in this table.

| Message in `error_log` | Cause | What to do |
| --- | --- | --- |
| A job timeout, a deadlock or a lock wait timeout. The status is `In Progress`. | The job ran out of time or waited for a lock. | Nothing. The repost goes on in the next run. This is not a failure. |
| `You cannot create or cancel any accounting entries within the closed Accounting Period` | A voucher that the repost changes is in a closed Accounting Period. | The user reopens the period, restarts the repost, and closes the period again. Or the user cancels the repost, and you offer an Adjustment Entry with `stock-valuation-fix.md` of this skill. |
| `Out of range value for column 'stock_value'`, or a numeric overflow | A rate that a user typed wrong, for example with too many digits, makes a value too large for the database. | Find the entry with the very large `incoming_rate` or `valuation_rate`. The user corrects that voucher. Then restart the repost. |
| `Debit and Credit not equal` | The GL entries of a voucher do not balance when the repost makes them again. | Give the voucher. Check it with `stock-valuation-bug-report.md` of this skill. |
| A voucher is `not found` | A Stock Ledger Entry belongs to a voucher that was deleted. | Give the entry and the voucher. Do not delete or change the entry. The user asks Frappe support or a developer to remove it. |

If the message is not in the table, show it to the user, and check it with `stock-valuation-bug-report.md` of this skill.

## 3. Restart the repost

After the cause is fixed, call run_action with the action `restart_reposting` on the Repost Item Valuation. It works only on a submitted repost with status `Failed`. Then start and check the reposts as in steps 3 to 6 of section 4a in `stock-valuation-fix.md`.

## 4. A stuck repost

1. Read Stock Reposting Settings. If `limit_reposting_timeslot` is on, reposts run only from `start_time` to `end_time`, except on the day in `limits_dont_apply_on`.
2. Read the Scheduled Job Type whose `method` is `erpnext.stock.doctype.repost_item_valuation.repost_item_valuation.repost_entries`. When `enable_parallel_reposting` of Stock Reposting Settings is on, read the one with `run_parallel_reposting` instead. Give `last_execution` and `stopped`.
3. If the job did not run for more than one hour in the time slot, the scheduler or the background workers can be down. Tell the user to ask the site administrator, or Frappe Cloud support.
4. Do not make another repost for the same item and warehouse. It waits behind the stuck one.

## 5. A long queue

Reposts run one after the other, in the order of their posting date and then of their creation. When `enable_parallel_reposting` of Stock Reposting Settings is on, reposts of different items run at the same time.

- Tell the user the count and the oldest posting date in the queue.
- Do not make reposts for items and warehouses that already have one in the queue.
