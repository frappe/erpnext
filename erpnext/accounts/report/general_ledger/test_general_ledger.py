# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# MIT License. See license.txt

import frappe
from frappe import qb
from frappe.utils import add_days, flt, today

from erpnext.accounts.default_accounts import UNREALIZED_EXCHANGE_GAIN_LOSS, set_default_account
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	BLANK_ACCOUNTING_DIMENSION,
	get_dimension_filter_condition,
)
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.accounts.report.general_ledger.general_ledger import execute, get_gl_entries
from erpnext.controllers.sales_and_purchase_return import make_return_doc
from erpnext.tests.utils import ERPNextTestSuite


class TestGeneralLedger(ERPNextTestSuite):
	def test_snapshot_reports_use_live_data_for_restricted_users(self):
		from importlib import import_module
		from unittest.mock import patch

		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		class SnapshotReached(Exception):
			pass

		restricted = make_fenced_user(
			"gl-snapshot-fenced@example.com", ["Accounts User"], [("Company", "_Test Company")]
		)
		unrestricted = make_fenced_user("gl-snapshot-open@example.com", ["Accounts User"])
		for report in ("general_ledger", "balance_sheet", "profit_and_loss_statement", "trial_balance"):
			module = import_module(f"erpnext.accounts.report.{report}.{report}")
			for user, expect_live in ((restricted, True), (unrestricted, False)):
				with (
					as_user(user),
					patch.object(module, "execute", return_value="live") as live,
					patch(
						"frappe.database.duckdb.database.get_latest_sync", side_effect=SnapshotReached
					) as sync,
				):
					try:
						result = module.execute_snapshot_report(frappe._dict(company="_Test Company"))
					except SnapshotReached:
						result = "snapshot"
				self.assertEqual(result, "live" if expect_live else "snapshot", f"{report} as {user}")
				self.assertEqual((live.called, sync.called), (expect_live, not expect_live))

	def setUp(self):
		self.company = "_Test Company"

	def test_gl_report_runs_with_remarks_length(self):
		# general_ledger_remarks_length adds `substr(remarks, 1, n) as remarks` to the raw SQL; the
		# alias must be unquoted to be valid on Postgres (a single-quoted alias is a string literal there).
		from frappe.utils import today

		frappe.db.set_single_value("Accounts Settings", "general_ledger_remarks_length", 50)

		create_sales_invoice(company=self.company)

		columns, data = execute(
			frappe._dict(
				{
					"company": self.company,
					"from_date": today(),
					"to_date": today(),
					"group_by": "Group by Voucher (Consolidated)",
					# required to reach the `substr(remarks, 1, n) as remarks` branch under test
					"show_remarks": True,
				}
			)
		)
		self.assertTrue(columns)
		self.assertTrue(data)
		self.assertTrue(any("remarks" in row for row in data))

	def test_blank_accounting_dimension_filter(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		blank_dimension_je = make_journal_entry("_Test Bank - _TC", "_Test Cash - _TC", 100, save=False)
		for account in blank_dimension_je.accounts:
			account.cost_center = None
			account.department = None
		blank_dimension_je.insert()
		blank_dimension_je.submit()
		frappe.db.set_value(
			"GL Entry",
			{"voucher_no": blank_dimension_je.name},
			{"cost_center": None, "department": None},
		)

		dimensioned_je = make_journal_entry("_Test Bank - _TC", "_Test Cash - _TC", 200, save=False)
		for account in dimensioned_je.accounts:
			account.department = "_Test Department - _TC"
		dimensioned_je.insert()
		dimensioned_je.submit()

		filters = frappe._dict(
			company=self.company,
			from_date=today(),
			to_date=today(),
			categorize_by="Categorize by Voucher",
		)

		def get_vouchers(**dimension_filters):
			report_filters = filters.copy()
			report_filters.update(dimension_filters)
			return {row.voucher_no for row in execute(report_filters)[1] if row.get("voucher_no")}

		all_vouchers = get_vouchers()
		self.assertLessEqual({blank_dimension_je.name, dimensioned_je.name}, all_vouchers)

		blank_cost_center_vouchers = get_vouchers(cost_center=[BLANK_ACCOUNTING_DIMENSION])
		self.assertIn(blank_dimension_je.name, blank_cost_center_vouchers)
		self.assertNotIn(dimensioned_je.name, blank_cost_center_vouchers)

		blank_department_vouchers = get_vouchers(department=[BLANK_ACCOUNTING_DIMENSION])
		self.assertIn(blank_dimension_je.name, blank_department_vouchers)
		self.assertNotIn(dimensioned_je.name, blank_department_vouchers)

		department_vouchers = get_vouchers(department=["_Test Department - _TC"])
		self.assertNotIn(blank_dimension_je.name, department_vouchers)
		self.assertIn(dimensioned_je.name, department_vouchers)

		all_department_vouchers = get_vouchers(
			department=[BLANK_ACCOUNTING_DIMENSION, "_Test Department - _TC"]
		)
		self.assertLessEqual({blank_dimension_je.name, dimensioned_je.name}, all_department_vouchers)

		gl_entry = frappe.qb.DocType("GL Entry")
		blank_department_condition = get_dimension_filter_condition(
			gl_entry.department, [BLANK_ACCOUNTING_DIMENSION]
		)
		query_builder_vouchers = set(
			frappe.qb.from_(gl_entry)
			.select(gl_entry.voucher_no)
			.where(gl_entry.voucher_no.isin([blank_dimension_je.name, dimensioned_je.name]))
			.where(blank_department_condition)
			.run(pluck=True)
		)
		self.assertEqual(query_builder_vouchers, {blank_dimension_je.name})

	def test_blank_dimension_filter_keeps_party_and_voucher(self):
		sales_invoice = create_sales_invoice(
			company=self.company,
			customer="_Test Customer",
			debit_to="Debtors - _TC",
		)
		frappe.db.set_value(
			"GL Entry",
			{"voucher_no": sales_invoice.name},
			{"department": None},
		)

		filters = frappe._dict(
			company=self.company,
			from_date=sales_invoice.posting_date,
			to_date=sales_invoice.posting_date,
			categorize_by="Categorize by Voucher (Consolidated)",
			department=[BLANK_ACCOUNTING_DIMENSION],
		)
		invoice_rows = [row for row in execute(filters)[1] if row.get("voucher_no") == sales_invoice.name]

		self.assertTrue(invoice_rows)
		self.assertIn("_Test Customer", {row.get("party") for row in invoice_rows})

	def test_dimension_columns_link_to_their_doctype(self):
		from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
			get_accounting_dimensions,
		)

		# a label that differs from the DocType
		frappe.db.set_value("Accounting Dimension", {"document_type": "Branch"}, "label", "Sales Branch")
		frappe.db.value_cache.clear()

		columns, _ = execute(
			frappe._dict(
				company=self.company,
				from_date=today(),
				to_date=today(),
				categorize_by="Categorize by Voucher (Consolidated)",
				include_dimensions=1,
			)
		)
		columns = {column["fieldname"]: column for column in columns}

		# Link columns let the report show the record's title and open the record
		dimensions = {"project": "Project", "cost_center": "Cost Center"}
		dimensions.update({d.fieldname: d.document_type for d in get_accounting_dimensions(as_list=False)})
		self.assertIn("Branch", dimensions.values())
		for fieldname, doctype in dimensions.items():
			self.assertEqual(columns[fieldname].get("fieldtype"), "Link", fieldname)
			self.assertEqual(columns[fieldname].get("options"), doctype, fieldname)

	def clear_old_entries(self):
		doctype_list = [
			"GL Entry",
			"Payment Ledger Entry",
			"Sales Invoice",
			"Purchase Invoice",
			"Payment Entry",
			"Journal Entry",
		]
		for doctype in doctype_list:
			qb.from_(qb.DocType(doctype)).delete().where(qb.DocType(doctype).company == self.company).run()

	def test_opening_total_and_closing_balances(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		self.clear_old_entries()
		# reuse bootstrap non-party accounts; clear_old_entries() leaves them clean of GL
		# balance sheet account, so the opening doesn't depend on whether -60 days crosses a fiscal year
		account = "_Test Cash - _TC"
		offset = "_Test Bank - _TC"
		make_journal_entry(account, offset, 1000, posting_date=add_days(today(), -60), submit=True)  # opening
		make_journal_entry(account, offset, 200, posting_date=today(), submit=True)  # in period

		filters = frappe._dict(
			company=self.company, from_date=add_days(today(), -30), to_date=today(), account=[account]
		)
		labelled = {row.get("account"): row for row in execute(filters)[1]}

		self.assertEqual(labelled["'Opening'"]["debit"], 1000)
		self.assertEqual(labelled["'Total'"]["debit"], 200)
		self.assertEqual(labelled["'Closing (Opening + Total)'"]["debit"], 1200)

	def test_opening_entries_are_summed_per_day(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		self.clear_old_entries()
		account = "_Test Cash - _TC"
		offset = "_Test Bank - _TC"
		for amount, days in ((1000, -60), (500, -60), (-300, -45), (200, 0)):
			make_journal_entry(account, offset, amount, posting_date=add_days(today(), days), submit=True)

		filters = frappe._dict(
			company=self.company,
			from_date=add_days(today(), -30),
			to_date=today(),
			account=[account],
			categorize_by="Categorize by Voucher (Consolidated)",
		)
		rows = {row.get("account"): row for row in execute(filters.copy())[1]}
		self.assertEqual(rows["'Opening'"]["balance"], 1200)
		self.assertEqual(rows["'Total'"]["debit"], 200)
		self.assertEqual(rows["'Closing (Opening + Total)'"]["balance"], 1400)

		# two opening days and one entry in the period
		self.assertEqual(len(get_gl_entries(filters.copy(), [], sum_opening_entries=True)), 3)
		self.assertEqual(len(get_gl_entries(filters.copy(), [])), 4)

	def test_pl_account_opening_excludes_previous_fiscal_years(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		self.clear_old_entries()
		# test fiscal years are calendar years
		pl_account = "_Test Account Cost for Goods Sold - _TC"
		bs_account = "_Test Cash - _TC"
		make_journal_entry(pl_account, bs_account, 1000, posting_date="2024-12-15", submit=True)  # last FY
		make_journal_entry(pl_account, bs_account, 300, posting_date="2025-03-10", submit=True)  # this FY
		make_journal_entry(pl_account, bs_account, 200, posting_date="2025-06-10", submit=True)  # in period

		def get_rows(account):
			filters = frappe._dict(
				company=self.company, from_date="2025-06-01", to_date="2025-06-30", account=[account]
			)
			return {row.get("account"): row for row in execute(filters)[1]}

		pl_rows = get_rows(pl_account)
		self.assertEqual(pl_rows["'Opening'"]["debit"] - pl_rows["'Opening'"]["credit"], 300)
		self.assertEqual(
			pl_rows["'Closing (Opening + Total)'"]["debit"]
			- pl_rows["'Closing (Opening + Total)'"]["credit"],
			500,
		)

		# balance sheet accounts still carry forward across fiscal years
		bs_rows = get_rows(bs_account)
		self.assertEqual(bs_rows["'Opening'"]["debit"] - bs_rows["'Opening'"]["credit"], -1300)

	def test_categorize_by_account_subtotals(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		self.clear_old_entries()
		# reuse bootstrap non-party accounts; clear_old_entries() leaves them clean of GL
		account_a = "_Test Account Cost for Goods Sold - _TC"
		account_b = "_Test Bank - _TC"
		offset = "_Test Cash - _TC"
		make_journal_entry(account_a, offset, 300, posting_date=today(), submit=True)
		make_journal_entry(account_b, offset, 400, posting_date=today(), submit=True)

		filters = frappe._dict(
			company=self.company,
			from_date=add_days(today(), -1),
			to_date=today(),
			categorize_by="Categorize by Account",
		)
		total_debits = [row["debit"] for row in execute(filters)[1] if row.get("account") == "'Total'"]

		# each account gets its own subtotal row, then a grand total (300 + 400) at the end
		self.assertIn(300, total_debits)
		self.assertIn(400, total_debits)
		self.assertEqual(total_debits[-1], 700)

	def test_party_filter_returns_only_that_party(self):
		self.clear_old_entries()
		create_sales_invoice(customer="_Test Customer", company=self.company, debit_to="Debtors - _TC")
		create_sales_invoice(customer="_Test Customer 1", company=self.company, debit_to="Debtors - _TC")

		filters = frappe._dict(
			company=self.company,
			from_date=add_days(today(), -1),
			to_date=today(),
			party_type="Customer",
			party=["_Test Customer"],
		)
		parties = {row.get("party") for row in execute(filters)[1] if row.get("party")}
		self.assertEqual(parties, {"_Test Customer"})

	def test_foreign_account_balance_after_exchange_rate_revaluation(self):
		"""
		Checks the correctness of balance after exchange rate revaluation
		"""
		# create a new account with USD currency
		account_name = "Test USD Account for Revalutation"
		company = "_Test Company"
		account = frappe.get_doc(
			{
				"account_name": account_name,
				"is_group": 0,
				"company": company,
				"root_type": "Asset",
				"report_type": "Balance Sheet",
				"account_currency": "USD",
				"parent_account": "Bank Accounts - _TC",
				"account_type": "Bank",
				"doctype": "Account",
			}
		)
		account.insert(ignore_if_duplicate=True)
		# create a JV to debit 1000 USD at 75 exchange rate
		jv = frappe.new_doc("Journal Entry")
		jv.posting_date = today()
		jv.company = company
		jv.multi_currency = 1
		jv.cost_center = "_Test Cost Center - _TC"
		jv.set(
			"accounts",
			[
				{
					"account": account.name,
					"debit_in_account_currency": 1000,
					"credit_in_account_currency": 0,
					"exchange_rate": 75,
					"cost_center": "_Test Cost Center - _TC",
				},
				{
					"account": "Cash - _TC",
					"debit_in_account_currency": 0,
					"credit_in_account_currency": 75000,
					"cost_center": "_Test Cost Center - _TC",
				},
			],
		)
		jv.save()
		jv.submit()
		# create a JV to credit 900 USD at 100 exchange rate
		jv = frappe.new_doc("Journal Entry")
		jv.posting_date = today()
		jv.company = company
		jv.multi_currency = 1
		jv.cost_center = "_Test Cost Center - _TC"
		jv.set(
			"accounts",
			[
				{
					"account": account.name,
					"debit_in_account_currency": 0,
					"credit_in_account_currency": 900,
					"exchange_rate": 100,
					"cost_center": "_Test Cost Center - _TC",
				},
				{
					"account": "Cash - _TC",
					"debit_in_account_currency": 90000,
					"credit_in_account_currency": 0,
					"cost_center": "_Test Cost Center - _TC",
				},
			],
		)
		jv.save()
		jv.submit()

		# create an exchange rate revaluation entry at 77 exchange rate
		revaluation = frappe.new_doc("Exchange Rate Revaluation")
		revaluation.posting_date = today()
		revaluation.company = company
		revaluation.set(
			"accounts",
			[
				{
					"account": account.name,
					"account_currency": "USD",
					"new_exchange_rate": 77,
					"new_balance_in_base_currency": 7700,
					"balance_in_base_currency": -15000,
					"balance_in_account_currency": 100,
					"current_exchange_rate": -150,
				}
			],
		)
		revaluation.save()
		revaluation.submit()

		# post journal entry to revaluate
		set_default_account(company, UNREALIZED_EXCHANGE_GAIN_LOSS, "_Test Exchange Gain/Loss - _TC")
		revaluation_jv = revaluation.make_jv_for_revaluation()
		revaluation_jv.cost_center = "_Test Cost Center - _TC"
		for acc in revaluation_jv.get("accounts"):
			acc.cost_center = "_Test Cost Center - _TC"
		revaluation_jv.save()
		revaluation_jv.submit()

		# check the balance of the account
		balance = frappe.get_all(
			"GL Entry",
			filters={"account": account.name},
			fields=[
				{"SUM": "debit_in_account_currency", "as": "debit"},
				{"SUM": "credit_in_account_currency", "as": "credit"},
			],
			group_by="account",
		)

		self.assertEqual(flt(balance[0].debit) - flt(balance[0].credit), 100)

		# check if general ledger shows correct balance
		columns, data = execute(
			frappe._dict(
				{
					"company": company,
					"from_date": today(),
					"to_date": today(),
					"account": [account.name],
					"categorize_by": "Categorize by Voucher (Consolidated)",
				}
			)
		)

		self.assertEqual(data[1]["account"], account.name)
		self.assertEqual(data[1]["debit"], 1000)
		self.assertEqual(data[1]["credit"], 0)
		self.assertEqual(data[2]["debit"], 0)
		self.assertEqual(data[2]["credit"], 900)
		self.assertEqual(data[3]["debit"], 100)
		self.assertEqual(data[3]["credit"], 100)

	def test_ignore_exchange_rate_journals_filter(self):
		# create a new account with USD currency
		account_name = "Test Debtors USD"
		company = "_Test Company"
		account = frappe.get_doc(
			{
				"account_name": account_name,
				"is_group": 0,
				"company": company,
				"root_type": "Asset",
				"report_type": "Balance Sheet",
				"account_currency": "USD",
				"parent_account": "Accounts Receivable - _TC",
				"account_type": "Receivable",
				"doctype": "Account",
			}
		)
		account.insert(ignore_if_duplicate=True)
		# create a JV to debit 1000 USD at 75 exchange rate
		jv = frappe.new_doc("Journal Entry")
		jv.posting_date = today()
		jv.company = company
		jv.multi_currency = 1
		jv.cost_center = "_Test Cost Center - _TC"
		jv.set(
			"accounts",
			[
				{
					"account": account.name,
					"party_type": "Customer",
					"party": "_Test Customer USD",
					"debit_in_account_currency": 1000,
					"credit_in_account_currency": 0,
					"exchange_rate": 75,
					"cost_center": "_Test Cost Center - _TC",
				},
				{
					"account": "Cash - _TC",
					"debit_in_account_currency": 0,
					"credit_in_account_currency": 75000,
					"cost_center": "_Test Cost Center - _TC",
				},
			],
		)
		jv.save()
		jv.submit()

		revaluation = frappe.new_doc("Exchange Rate Revaluation")
		revaluation.posting_date = today()
		revaluation.company = company
		accounts = revaluation.get_accounts_data()
		revaluation.extend("accounts", accounts)
		row = revaluation.accounts[0]
		row.new_exchange_rate = 83
		row.new_balance_in_base_currency = flt(row.new_exchange_rate * flt(row.balance_in_account_currency))
		row.gain_loss = row.new_balance_in_base_currency - flt(row.balance_in_base_currency)
		revaluation.set_total_gain_loss()
		revaluation = revaluation.save().submit()

		# post journal entry for Revaluation doc
		set_default_account(company, UNREALIZED_EXCHANGE_GAIN_LOSS, "_Test Exchange Gain/Loss - _TC")
		revaluation_jv = revaluation.make_jv_for_revaluation()
		revaluation_jv.cost_center = "_Test Cost Center - _TC"
		for acc in revaluation_jv.get("accounts"):
			acc.cost_center = "_Test Cost Center - _TC"
		revaluation_jv.save()
		revaluation_jv.submit()

		# With ignore_err enabled
		columns, data = execute(
			frappe._dict(
				{
					"company": company,
					"from_date": today(),
					"to_date": today(),
					"account": [account.name],
					"categorize_by": "Categorize by Voucher (Consolidated)",
					"ignore_err": True,
				}
			)
		)
		self.assertNotIn(revaluation_jv.name, set([x.voucher_no for x in data]))

		# Without ignore_err enabled
		columns, data = execute(
			frappe._dict(
				{
					"company": company,
					"from_date": today(),
					"to_date": today(),
					"account": [account.name],
					"categorize_by": "Categorize by Voucher (Consolidated)",
					"ignore_err": False,
				}
			)
		)
		self.assertIn(revaluation_jv.name, set([x.voucher_no for x in data]))

	def test_ignore_cr_dr_notes_filter(self):
		si = create_sales_invoice()

		cr_note = make_return_doc(si.doctype, si.name)
		cr_note.submit()

		pr = frappe.get_doc("Payment Reconciliation")
		pr.company = si.company
		pr.party_type = "Customer"
		pr.party = si.customer
		pr.receivable_payable_account = si.debit_to

		pr.get_unreconciled_entries()

		invoices = [invoice.as_dict() for invoice in pr.invoices if invoice.invoice_number == si.name]
		payments = [payment.as_dict() for payment in pr.payments if payment.reference_name == cr_note.name]
		pr.allocate_entries(frappe._dict({"invoices": invoices, "payments": payments}))
		pr.reconcile()

		system_generated_journal = frappe.db.get_all(
			"Journal Entry",
			filters={
				"docstatus": 1,
				"reference_type": si.doctype,
				"reference_name": si.name,
				"voucher_type": "Credit Note",
				"is_system_generated": True,
			},
			fields=["name"],
		)
		self.assertEqual(len(system_generated_journal), 1)
		expected = set([si.name, cr_note.name, system_generated_journal[0].name])
		# Without ignore_cr_dr_notes
		columns, data = execute(
			frappe._dict(
				{
					"company": si.company,
					"from_date": si.posting_date,
					"to_date": si.posting_date,
					"account": [si.debit_to],
					"categorize_by": "Categorize by Voucher (Consolidated)",
					"ignore_cr_dr_notes": False,
				}
			)
		)
		actual = set([x.voucher_no for x in data if x.voucher_no])
		self.assertEqual(expected, actual)

		# Without ignore_cr_dr_notes
		expected = set([si.name, cr_note.name])
		columns, data = execute(
			frappe._dict(
				{
					"company": si.company,
					"from_date": si.posting_date,
					"to_date": si.posting_date,
					"account": [si.debit_to],
					"categorize_by": "Categorize by Voucher (Consolidated)",
					"ignore_cr_dr_notes": True,
				}
			)
		)
		actual = set([x.voucher_no for x in data if x.voucher_no])
		self.assertEqual(expected, actual)

	def test_categorize_by_party_separates_party_types(self):
		self.clear_old_entries()
		party = "_Test Customer"
		if not frappe.db.exists("Supplier", party):
			frappe.get_doc(
				doctype="Supplier", supplier_name=party, supplier_group="_Test Supplier Group"
			).insert(set_name=party)
		opening_date, period_date = add_days(today(), -60), today()
		self.make_party_journal_entry("Debtors - _TC", "Customer", party, 1000, opening_date)
		self.make_party_journal_entry("Debtors - _TC", "Customer", party, 200, period_date)
		self.make_party_journal_entry("Creditors - _TC", "Supplier", party, -400, opening_date)
		self.make_party_journal_entry("Creditors - _TC", "Supplier", party, -50, period_date)

		filters = frappe._dict(
			company=self.company,
			from_date=add_days(today(), -30),
			to_date=today(),
			categorize_by="Categorize by Party",
		)
		closing_rows = [r for r in execute(filters)[1] if r.get("account") == "'Closing (Opening + Total)'"]

		# one closing row per party type, then the grand closing
		self.assertEqual(sorted(r["debit"] - r["credit"] for r in closing_rows[:-1]), [-450, 1200])

	def make_party_journal_entry(self, account, party_type, party, amount, posting_date):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		jv = make_journal_entry(account, "_Test Bank - _TC", amount, posting_date=posting_date, save=False)
		jv.accounts[0].update({"party_type": party_type, "party": party})
		jv.insert()
		jv.submit()
		return jv

	def test_company_currency_amounts_for_foreign_currency_account(self):
		account = frappe.get_doc(
			doctype="Account",
			account_name="Test USD Account for Company Currency",
			company=self.company,
			parent_account="Bank Accounts - _TC",
			account_type="Bank",
			account_currency="USD",
		).insert(ignore_if_duplicate=True)
		jv = frappe.new_doc("Journal Entry", posting_date=today(), company=self.company, multi_currency=1)
		jv.append(
			"accounts", {"account": account.name, "debit_in_account_currency": 100, "exchange_rate": 80}
		)
		jv.append("accounts", {"account": "Cash - _TC", "credit_in_account_currency": 8000})
		jv.submit()

		filters = frappe._dict(
			company=self.company,
			from_date=today(),
			to_date=today(),
			account=[account.name],
			show_amount_in_company_currency=1,
		)
		total = next(r for r in execute(filters)[1] if r.get("account") == "'Total'")

		self.assertEqual(total["debit"], 8000)
		self.assertEqual(total["presentation_currency"], "INR")

		filters.update(show_amount_in_company_currency=0, presentation_currency="USD")
		total = next(r for r in execute(filters)[1] if r.get("account") == "'Total'")
		self.assertEqual(total["debit"], 100)

	def test_convert_at_reporting_date_rate_for_foreign_currency_account(self):
		from erpnext.accounts.report import utils as report_utils

		account = frappe.get_doc(
			doctype="Account",
			account_name="Test USD Account for Reporting Date Rate",
			company=self.company,
			parent_account="Bank Accounts - _TC",
			account_type="Bank",
			account_currency="USD",
		).insert(ignore_if_duplicate=True)
		jv = frappe.new_doc(
			"Journal Entry", posting_date=add_days(today(), -10), company=self.company, multi_currency=1
		)
		jv.append(
			"accounts", {"account": account.name, "debit_in_account_currency": 100, "exchange_rate": 80}
		)
		jv.append("accounts", {"account": "Cash - _TC", "credit_in_account_currency": 8000})
		jv.submit()

		frappe.db.delete("Currency Exchange", {"from_currency": "USD", "to_currency": "INR"})
		frappe.get_doc(
			doctype="Currency Exchange",
			date=today(),
			from_currency="USD",
			to_currency="INR",
			exchange_rate=100,
		).insert()
		exchange_rates = getattr(report_utils, "__exchange_rates")
		exchange_rates.clear()
		self.addCleanup(exchange_rates.clear)

		filters = frappe._dict(
			company=self.company,
			from_date=add_days(today(), -5),
			to_date=today(),
			account=[account.name],
		)
		opening = next(r for r in execute(filters)[1] if r.get("account") == "'Opening'")
		self.assertEqual(opening["debit"], 100)

		filters.update(convert_at_reporting_date_rate=1, presentation_currency=None)
		opening = next(r for r in execute(filters)[1] if r.get("account") == "'Opening'")
		self.assertEqual(opening["debit"], 80)
		self.assertEqual(opening["presentation_currency"], "USD")

	def test_presentation_currency_without_exchange_rate(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry
		from erpnext.accounts.report import utils as report_utils

		for from_currency, to_currency in (("USD", "INR"), ("INR", "USD")):
			frappe.db.delete(
				"Currency Exchange", {"from_currency": from_currency, "to_currency": to_currency}
			)
		frappe.db.set_single_value("Currency Exchange Settings", "disabled", 1)
		exchange_rates = getattr(report_utils, "__exchange_rates")
		exchange_rates.clear()
		self.addCleanup(exchange_rates.clear)
		jv = make_journal_entry("_Test Bank - _TC", "_Test Cash - _TC", 8000, submit=True)
		filters = frappe._dict(
			company=self.company,
			from_date=today(),
			to_date=today(),
			account=["_Test Bank - _TC"],
			voucher_no=jv.name,
			presentation_currency="USD",
		)

		self.assertRaisesRegex(
			frappe.ValidationError, "Exchange rate from .*USD.* to .*INR", execute, filters
		)

		frappe.get_doc(
			doctype="Currency Exchange",
			date=today(),
			from_currency="USD",
			to_currency="INR",
			exchange_rate=80,
		).insert()
		total = next(r for r in execute(filters)[1] if r.get("account") == "'Total'")
		self.assertEqual(total["debit"], 100)

	def test_categorize_by_voucher_separates_voucher_types(self):
		from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry

		self.clear_old_entries()
		shared_name = "_Test GL Shared Voucher Name"
		jv = make_journal_entry("_Test Bank - _TC", "_Test Cash - _TC", 300, save=False)
		jv.insert(set_name=shared_name)
		jv.submit()
		si = create_sales_invoice(company=self.company, rate=1000, do_not_save=True)
		si.insert(set_name=shared_name)
		si.submit()

		filters = frappe._dict(
			company=self.company, from_date=today(), to_date=today(), categorize_by="Categorize by Voucher"
		)
		total_debits = [r["debit"] for r in execute(filters)[1] if r.get("account") == "'Total'"]

		self.assertEqual(sorted(total_debits[:-1]), [300, 1000])
