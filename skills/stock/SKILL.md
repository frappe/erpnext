---
name: stock
description: ERPNext stock work. Use when the user asks to audit, check or fix stock valuation, valuation rate, stock value, balance qty or stock ledger differences, when the stock value does not match the stock accounts in the GL, when a Repost Item Valuation failed, is stuck or waits in a long queue, to repost or adjust stock values, or to find out if a valuation difference is a bug in the code.
---

# Stock

Each task has its own file in this skill. Find the task below, then call load_skill with the name of this skill and the file name as `file`. Follow that file.

| Task | File |
| --- | --- |
| Find and fix stock valuation differences with the Stock Valuation Comparison report, by a repost or a draft Adjustment Entry. Also a value that the user says is wrong when the report has no rows. | `stock-valuation-fix.md` |
| Find and fix differences between the stock value and the stock accounts in the GL, with the Stock and Account Value Comparison report. | `stock-account-value-fix.md` |
| Find why a Repost Item Valuation failed, is stuck, or waits in a long queue. | `stock-repost-failure.md` |
| Find out if a valuation difference comes from a bug in the code, for example when a repost does not remove it, and draft an issue for the user to report. | `stock-valuation-bug-report.md` |
