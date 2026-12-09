# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from datetime import timedelta

import frappe
import frappe.desk.notifications
from dateutil.relativedelta import relativedelta
from frappe import _
from frappe.query_builder import Case
from frappe.query_builder.functions import Count, IfNull, Sum
from frappe.utils import (
	add_to_date,
	flt,
	fmt_money,
	format_time,
	formatdate,
	get_email_address,
	get_link_to_report,
	get_url_to_form,
	get_url_to_list,
	get_user_display_id,
	now_datetime,
	today,
)

import erpnext
from erpnext.accounts.utils import get_balance_on, get_count_on, get_fiscal_year, get_fiscal_years

user_specific_content = ["calendar_events", "todo_list"]

from frappe.model.document import Document


class EmailDigest(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.setup.doctype.email_digest_recipient.email_digest_recipient import (
			EmailDigestRecipient,
		)

		add_quote: DF.Check
		bank_balance: DF.Check
		calendar_events: DF.Check
		company: DF.Link
		credit_balance: DF.Check
		enabled: DF.Check
		expense_year_to_date: DF.Check
		expenses_booked: DF.Check
		frequency: DF.Literal["Daily", "Weekly", "Monthly"]
		income: DF.Check
		income_year_to_date: DF.Check
		invoiced_amount: DF.Check
		issue: DF.Check
		new_quotations: DF.Check
		next_send: DF.Data | None
		notifications: DF.Check
		payables: DF.Check
		pending_quotations: DF.Check
		project: DF.Check
		purchase_invoice: DF.Check
		purchase_order: DF.Check
		purchase_orders_items_overdue: DF.Check
		purchase_orders_to_bill: DF.Check
		purchase_orders_to_receive: DF.Check
		recipients: DF.TableMultiSelect[EmailDigestRecipient]
		sales_invoice: DF.Check
		sales_order: DF.Check
		sales_orders_to_bill: DF.Check
		sales_orders_to_deliver: DF.Check
		todo_list: DF.Check
	# end: auto-generated types

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)

		self.from_date, self.to_date = self.get_from_to_date()
		self.set_dates()
		self._accounts = {}
		self.currency = frappe.db.get_value("Company", self.company, "default_currency")

	def validate(self):
		valid_users = self.get_eligible_recipients()
		for row in self.recipients:
			# an empty row is caught by the mandatory check
			if row.recipient and row.recipient not in valid_users:
				frappe.throw(
					_("Row {0}: Recipient {1} must be an enabled System User.").format(
						row.idx, get_user_display_id(row.recipient)
					)
				)

	def get_eligible_recipients(self):
		recipients = [row.recipient for row in self.recipients if row.recipient]
		if not recipients:
			return set()
		return set(
			frappe.get_all(
				"User",
				filters={"name": ["in", recipients], "enabled": 1, "user_type": "System User"},
				pluck="name",
			)
		)

	@frappe.whitelist(methods=["POST"])
	def send(self):
		self._send()

	def _send(self, continue_on_error=False):
		valid_users = self.get_eligible_recipients()
		for row in self.recipients:
			if row.recipient not in valid_users:
				continue
			frappe.db.savepoint("email_digest_recipient")
			try:
				self.send_to_recipient(row.recipient)
			except Exception:
				frappe.db.rollback(save_point="email_digest_recipient")
				if not continue_on_error:
					raise
				frappe.log_error(
					title=f"Email Digest {self.name} failed for {get_user_display_id(row.recipient)}"
				)

	def send_to_recipient(self, recipient):
		original_session = frappe._dict(frappe.session)
		original_form = frappe.local.form_dict
		try:
			# nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser -- renders as each recipient, restored in finally
			frappe.set_user(recipient)
			if not self.can_receive_financial_cards():
				return
			message = self.get_msg_html()
		finally:
			# nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser -- renders as each recipient, restored in finally
			frappe.set_user(original_session.user)
			frappe.local.session.update(original_session)
			frappe.local.form_dict = original_form
		if message:
			frappe.sendmail(
				recipients=get_email_address(recipient),
				subject=_("{0} Digest").format(_(self.frequency)),
				message=message,
				reference_doctype=self.doctype,
				reference_name=self.name,
				unsubscribe_message=_("Unsubscribe from this Email Digest"),
			)

	def can_receive_financial_cards(self):
		"""Company-wide cards require access to all contributing company records."""
		sections = {
			"Account": (
				"income",
				"expenses_booked",
				"income_year_to_date",
				"expense_year_to_date",
				"bank_balance",
				"credit_balance",
				"invoiced_amount",
				"payables",
			),
			"GL Entry": (
				"income",
				"expenses_booked",
				"income_year_to_date",
				"expense_year_to_date",
				"bank_balance",
				"credit_balance",
				"invoiced_amount",
				"payables",
			),
			"Sales Order": ("sales_order", "sales_orders_to_bill", "sales_orders_to_deliver"),
			"Purchase Order": ("purchase_order", "purchase_orders_to_bill", "purchase_orders_to_receive"),
			"Sales Invoice": ("sales_invoice",),
			"Purchase Invoice": ("purchase_invoice",),
			"Quotation": ("new_quotations", "pending_quotations"),
		}
		doctypes = [
			doctype for doctype, fields in sections.items() if any(self.get(field) for field in fields)
		]
		if not doctypes:
			return True
		if not frappe.has_permission("Company", "read", doc=self.company):
			return False
		for doctype in doctypes:
			if not frappe.has_permission(doctype, "read"):
				return False
			filters = {"company": self.company}
			visible = frappe.get_list(doctype, filters=filters, fields=[{"COUNT": "*", "as": "count"}])[
				0
			].count
			if visible != frappe.db.count(doctype, filters):
				return False
		return True

	def get_msg_html(self):
		"""Build email digest content"""
		previous = frappe.flags.get("ignore_account_permission")
		try:
			return self._get_msg_html()
		finally:
			frappe.flags.ignore_account_permission = previous

	def _get_msg_html(self):
		from erpnext.setup.doctype.email_digest.quotes import get_random_quote

		context = frappe._dict()
		context.update(self.__dict__)

		self.set_title(context)
		self.set_style(context)
		self.set_accounting_cards(context)

		if self.get("calendar_events"):
			context.events, context.event_count = self.get_calendar_events()
		if self.get("todo_list"):
			context.todo_list = self.get_todo_list()
			context.todo_count = self.get_todo_count()
		if self.get("notifications"):
			context.notifications = self.get_notifications()
		if self.get("issue"):
			context.issue_list = self.get_issue_list()
			context.issue_count = self.get_issue_count()
		if self.get("project"):
			context.project_list = self.get_project_list()
			context.project_count = self.get_project_count()

		quote = get_random_quote()
		context.quote = {"text": quote[0], "author": quote[1]}

		if self.get("purchase_orders_items_overdue"):
			context.purchase_orders_items_overdue_map = self.get_purchase_orders_items_overdue_list()

		if not context:
			return None

		# style
		return frappe.render_template(
			"erpnext/setup/doctype/email_digest/templates/default.html", context, is_path=True
		)

	def set_title(self, context):
		"""Set digest title"""
		if self.frequency == "Daily":
			context.title = _("Daily Reminders")
			context.subtitle = _("Pending activities for today")
		elif self.frequency == "Weekly":
			context.title = _("This Week's Summary")
			context.subtitle = _("Summary for this week and pending activities")
		elif self.frequency == "Monthly":
			context.title = _("This Month's Summary")
			context.subtitle = _("Summary for this month and pending activities")

	def set_style(self, context):
		"""Set standard digest style"""
		context.text_muted = "#8D99A6"
		context.text_color = "#36414C"
		context.h1 = "margin-bottom: 30px; margin-top: 40px; font-weight: 400; font-size: 30px;"
		context.h2 = "margin-bottom: 30px; margin-top: -20px; font-weight: 400; font-size: 20px;"
		context.label_css = f"""display: inline-block; color: {context.text_muted};
			padding: 3px 7px; margin-right: 7px;"""
		context.section_head = "margin-top: 60px; font-size: 16px;"
		context.line_item = "padding: 5px 0px; margin: 0; border-bottom: 1px solid #d1d8dd;"
		context.link_css = f"color: {context.text_color}; text-decoration: none;"

	def get_notifications(self):
		"""Get notifications for user"""
		notifications = frappe.desk.notifications.get_notifications()

		notifications = sorted(notifications.get("open_count_doctype", {}).items(), key=lambda a: a[1])

		notifications = [
			{"key": n[0], "value": n[1], "link": get_url_to_list(n[0])} for n in notifications if n[1]
		]

		return notifications

	def get_calendar_events(self):
		"""Get calendar events for given user"""
		from frappe.desk.doctype.event.event import get_events

		from_date, to_date = get_future_date_for_calendaer_event(self.frequency)

		events = get_events(from_date, to_date)

		event_count = 0
		for _i, e in enumerate(events):
			e.starts_on_label = format_time(e.starts_on)
			e.ends_on_label = format_time(e.ends_on) if e.ends_on else None
			e.date = formatdate(e.starts)
			e.link = get_url_to_form("Event", e.name)
			event_count += 1

		return events, event_count

	def get_todo_list(self, user_id=None):
		"""Get to-do list"""
		if not user_id:
			user_id = frappe.session.user

		todo = frappe.qb.DocType("ToDo")
		# matches MySQL field(priority,'High','Medium','Low'): unknown/empty/NULL -> 0 (sorts first)
		priority_order = (
			Case()
			.when(todo.priority == "High", 1)
			.when(todo.priority == "Medium", 2)
			.when(todo.priority == "Low", 3)
			.else_(0)
		)
		todo_list = (
			frappe.qb.from_(todo)
			.select(todo.star)
			.where(((todo.owner == user_id) | (todo.assigned_by == user_id)) & (todo.status == "Open"))
			.orderby(priority_order)
			.orderby(IfNull(todo.date, "1000-01-01"))  # NULL dates first, as MariaDB `date asc` did
			.orderby(todo.name)
			.limit(20)
			.run(as_dict=True)
		)

		for t in todo_list:
			t.link = get_url_to_form("ToDo", t.name)

		return todo_list

	def get_todo_count(self, user_id=None):
		"""Get count of Todo"""
		if not user_id:
			user_id = frappe.session.user

		todo = frappe.qb.DocType("ToDo")
		return (
			frappe.qb.from_(todo)
			.select(Count("*"))
			.where((todo.status == "Open") & ((todo.owner == user_id) | (todo.assigned_by == user_id)))
			.run()
		)[0][0]

	def get_issue_list(self, user_id=None):
		"""Get issue list"""
		if not user_id:
			user_id = frappe.session.user

		if not frappe.has_permission("Issue", "read", user=user_id):
			return None

		issue_list = frappe.get_list(
			"Issue",
			user=user_id,
			filters={"status": ["in", ["Replied", "Open"]]},
			fields=["*"],
			order_by="creation asc",
			limit=10,
		)

		for t in issue_list:
			t.link = get_url_to_form("Issue", t.name)

		return issue_list

	def get_issue_count(self):
		"""Get count of Issue"""
		if not frappe.has_permission("Issue", "read"):
			return 0
		return frappe.get_list(
			"Issue", filters={"status": ["in", ["Open", "Replied"]]}, fields=[{"COUNT": "*", "as": "count"}]
		)[0].count

	def get_project_list(self, user_id=None):
		"""Get project list"""
		if not user_id:
			user_id = frappe.session.user

		if not frappe.has_permission("Project", "read", user=user_id):
			return []

		project_list = frappe.get_list(
			"Project",
			user=user_id,
			filters={"status": "Open", "project_type": "External"},
			fields=["*"],
			order_by="creation asc",
			limit=10,
		)

		for t in project_list:
			t.link = get_url_to_form("Project", t.name)

		return project_list

	def get_project_count(self):
		"""Get count of Project"""
		if not frappe.has_permission("Project", "read"):
			return 0
		return frappe.get_list(
			"Project",
			filters={"status": "Open", "project_type": "External"},
			fields=[{"COUNT": "*", "as": "count"}],
		)[0].count

	def set_accounting_cards(self, context):
		"""Create accounting cards if checked."""
		previous = frappe.flags.get("ignore_account_permission")
		frappe.flags.ignore_account_permission = True
		try:
			self._set_accounting_cards(context)
		finally:
			frappe.flags.ignore_account_permission = previous

	def _set_accounting_cards(self, context):
		cache = frappe.cache()
		context.cards = []
		for key in (
			"income",
			"expenses_booked",
			"income_year_to_date",
			"expense_year_to_date",
			"bank_balance",
			"credit_balance",
			"invoiced_amount",
			"payables",
			"sales_orders_to_bill",
			"purchase_orders_to_bill",
			"sales_order",
			"purchase_order",
			"sales_orders_to_deliver",
			"purchase_orders_to_receive",
			"sales_invoice",
			"purchase_invoice",
			"new_quotations",
			"pending_quotations",
		):
			if self.get(key):
				cache_key = f"email_digest:card:{self.company}:{self.frequency}:{key}:{self.from_date}"
				card = cache.get(cache_key)

				if card:
					card = frappe.safe_eval(card)

				else:
					card = frappe._dict(getattr(self, "get_" + key)())

					# format values
					if card.last_value:
						card.diff = int(flt(card.value - card.last_value) / card.last_value * 100)
						if card.diff < 0:
							card.diff = str(card.diff)
							card.gain = False
						else:
							card.diff = "+" + str(card.diff)
							card.gain = True

						if key == "credit_balance":
							card.last_value = card.last_value * -1
						card.last_value = self.fmt_money(
							card.last_value, False if key in ("bank_balance", "credit_balance") else True
						)

					if card.billed_value:
						card.billed = int(flt(card.billed_value) / card.value * 100)
						card.billed = "% Billed " + str(card.billed)

					if card.delivered_value:
						card.delivered = int(flt(card.delivered_value) / card.value * 100)
						if key == "pending_sales_orders":
							card.delivered = "% Delivered " + str(card.delivered)
						else:
							card.delivered = "% Received " + str(card.delivered)

					if key == "credit_balance":
						card.value = card.value * -1
					card.value = self.fmt_money(
						card.value, False if key in ("bank_balance", "credit_balance") else True
					)

					cache.set_value(cache_key, card, expires_in_sec=24 * 60 * 60)

				context.cards.append(card)

	def get_income(self):
		"""Get income for given period"""
		income, past_income, count = self.get_period_amounts(self.get_roots("income"), "income")

		income_account = frappe.db.get_all(
			"Account",
			fields=["name"],
			filters={"root_type": "Income", "parent_account": "", "company": self.company},
		)

		label = get_link_to_report(
			"General Ledger",
			self.meta.get_translated_label("income"),
			filters={
				"from_date": self.future_from_date,
				"to_date": self.future_to_date,
				"account": income_account[0].name,
				"company": self.company,
			},
		)
		return {"label": label, "value": income, "last_value": past_income, "count": count}

	def get_income_year_to_date(self):
		"""Get income to date"""
		return self.get_year_to_date_balance("income", "income")

	def get_expense_year_to_date(self):
		"""Get income to date"""
		return self.get_year_to_date_balance("expense", "expenses_booked")

	def get_year_to_date_balance(self, root_type, fieldname):
		"""Get income to date"""
		balance = 0.0
		count = 0
		fiscal_year = get_digest_fiscal_year(self.future_to_date)

		if fiscal_year:
			for account in self.get_root_type_accounts(root_type):
				balance += get_balance_on(account, date=self.future_to_date, start_date=fiscal_year[1])
				count += get_count_on(account, fieldname, date=self.future_to_date)

		if fieldname == "income":
			filters = {"currency": self.currency}
			label = get_link_to_report(
				"Profit and Loss Statement",
				label=self.meta.get_translated_label(root_type + "_year_to_date"),
				filters=filters,
			)

		elif fieldname == "expenses_booked":
			filters = {"currency": self.currency}
			label = get_link_to_report(
				"Profit and Loss Statement",
				label=self.meta.get_translated_label(root_type + "_year_to_date"),
				filters=filters,
			)

		return {"label": label, "value": balance, "count": count}

	def get_bank_balance(self):
		# account is of type "Bank" and root_type is Asset
		return self.get_type_balance("bank_balance", "Bank", root_type="Asset")

	def get_credit_balance(self):
		# account is of type "Bank" and root_type is Liability
		return self.get_type_balance("credit_balance", "Bank", root_type="Liability")

	def get_payables(self):
		return self.get_type_balance("payables", "Payable")

	def get_invoiced_amount(self):
		return self.get_type_balance("invoiced_amount", "Receivable")

	def get_expenses_booked(self):
		expenses, past_expenses, count = self.get_period_amounts(self.get_roots("expense"), "expenses_booked")

		expense_account = frappe.db.get_all(
			"Account",
			fields=["name"],
			filters={"root_type": "Expense", "parent_account": "", "company": self.company},
		)

		label = get_link_to_report(
			"General Ledger",
			self.meta.get_translated_label("expenses_booked"),
			filters={
				"company": self.company,
				"from_date": self.future_from_date,
				"to_date": self.future_to_date,
				"account": expense_account[0].name,
			},
		)
		return {"label": label, "value": expenses, "last_value": past_expenses, "count": count}

	def get_period_amounts(self, accounts, fieldname):
		"""Get amounts for current and past periods"""
		balance = past_balance = 0.0
		count = 0
		for account in accounts:
			balance += get_incomes_expenses_for_period(account, self.future_from_date, self.future_to_date)
			past_balance += get_incomes_expenses_for_period(account, self.past_from_date, self.past_to_date)
			count += get_count_for_period(account, fieldname, self.future_from_date, self.future_to_date)

		return balance, past_balance, count

	def get_sales_orders_to_bill(self):
		"""Get value not billed"""

		so = frappe.qb.DocType("Sales Order")
		value, count = (
			frappe.qb.from_(so)
			.select(
				IfNull(Sum(so.base_grand_total) - Sum(so.base_grand_total * so.per_billed / 100), 0),
				Count("*"),
			)
			.where(
				(so.transaction_date <= self.future_to_date)
				& (so.docstatus == 1)
				& (so.billing_status != "Fully Billed")
				& (so.company == self.company)
				& so.status.notin(["Closed", "Cancelled", "Completed"])
			)
			.run()
		)[0]

		label = get_link_to_report(
			"Sales Order",
			label=self.meta.get_translated_label("sales_orders_to_bill"),
			report_type="Report Builder",
			doctype="Sales Order",
			filters={
				"status": [["!=", "Closed"], ["!=", "Cancelled"], ["!=", "Completed"]],
				"docstatus": 1,
				"per_billed": [["<", 100]],
				"transaction_date": [["<=", self.future_to_date]],
				"company": self.company,
			},
		)

		return {"label": label, "value": value, "count": count}

	def get_sales_orders_to_deliver(self):
		"""Get value not delivered"""

		so = frappe.qb.DocType("Sales Order")
		value, count = (
			frappe.qb.from_(so)
			.select(
				IfNull(Sum(so.base_grand_total) - Sum(so.base_grand_total * so.per_delivered / 100), 0),
				Count("*"),
			)
			.where(
				(so.transaction_date <= self.future_to_date)
				& (so.docstatus == 1)
				& (so.delivery_status != "Fully Delivered")
				& (so.company == self.company)
				& so.status.notin(["Closed", "Cancelled", "Completed"])
			)
			.run()
		)[0]

		label = get_link_to_report(
			"Sales Order",
			label=self.meta.get_translated_label("sales_orders_to_deliver"),
			report_type="Report Builder",
			doctype="Sales Order",
			filters={
				"status": [["!=", "Closed"], ["!=", "Cancelled"], ["!=", "Completed"]],
				"delivery_status": [["!=", "Fully Delivered"]],
				"docstatus": 1,
				"transaction_date": [["<=", self.future_to_date]],
				"company": self.company,
			},
		)

		return {"label": label, "value": value, "count": count}

	def get_purchase_orders_to_receive(self):
		"""Get value not received"""

		po = frappe.qb.DocType("Purchase Order")
		value, count = (
			frappe.qb.from_(po)
			.select(
				IfNull(Sum(po.base_grand_total) - Sum(po.base_grand_total * po.per_received / 100), 0),
				Count("*"),
			)
			.where(
				(po.transaction_date <= self.future_to_date)
				& (po.docstatus == 1)
				& (po.per_received < 100)
				& (po.company == self.company)
				& po.status.notin(["Closed", "Cancelled", "Completed"])
			)
			.run()
		)[0]

		label = get_link_to_report(
			"Purchase Order",
			label=self.meta.get_translated_label("purchase_orders_to_receive"),
			report_type="Report Builder",
			doctype="Purchase Order",
			filters={
				"status": [["!=", "Closed"], ["!=", "Cancelled"], ["!=", "Completed"]],
				"per_received": [["<", 100]],
				"docstatus": 1,
				"transaction_date": [["<=", self.future_to_date]],
				"company": self.company,
			},
		)

		return {"label": label, "value": value, "count": count}

	def get_purchase_orders_to_bill(self):
		"""Get purchase not billed"""

		po = frappe.qb.DocType("Purchase Order")
		value, count = (
			frappe.qb.from_(po)
			.select(
				IfNull(Sum(po.base_grand_total) - Sum(po.base_grand_total * po.per_billed / 100), 0),
				Count("*"),
			)
			.where(
				(po.transaction_date <= self.future_to_date)
				& (po.docstatus == 1)
				& (po.per_billed < 100)
				& (po.company == self.company)
				& po.status.notin(["Closed", "Cancelled", "Completed"])
			)
			.run()
		)[0]

		label = get_link_to_report(
			"Purchase Order",
			label=self.meta.get_translated_label("purchase_orders_to_bill"),
			report_type="Report Builder",
			doctype="Purchase Order",
			filters={
				"status": [["!=", "Closed"], ["!=", "Cancelled"], ["!=", "Completed"]],
				"per_billed": [["<", 100]],
				"docstatus": 1,
				"transaction_date": [["<=", self.future_to_date]],
				"company": self.company,
			},
		)

		return {"label": label, "value": value, "count": count}

	def get_type_balance(self, fieldname, account_type, root_type=None):
		# Receivables and payables include the advance accounts of their side, as the AR/AP reports do.
		account_types = (
			erpnext.get_side_account_types(account_type)
			if account_type in ("Receivable", "Payable")
			else [account_type]
		)
		filters = {"account_type": ["in", account_types], "company": self.company, "is_group": 0}
		if root_type:
			filters["root_type"] = root_type
		accounts = frappe.get_all("Account", filters=filters, pluck="name")

		balance = prev_balance = 0.0
		count = 0
		for account in accounts:
			balance += get_balance_on(account, date=self.future_to_date, in_account_currency=False)
			count += get_count_on(account, fieldname, date=self.future_to_date)
			prev_balance += get_balance_on(account, date=self.past_to_date, in_account_currency=False)

		if fieldname in ("bank_balance", "credit_balance"):
			label = ""
			if fieldname == "bank_balance":
				filters = {
					"root_type": "Asset",
					"account_type": "Bank",
					"report_date": self.future_to_date,
					"company": self.company,
				}
				label = get_link_to_report(
					"Account Balance",
					label=self.meta.get_translated_label(fieldname),
					filters=filters,
				)
			else:
				filters = {
					"root_type": "Liability",
					"account_type": "Bank",
					"report_date": self.future_to_date,
					"company": self.company,
				}
				label = get_link_to_report(
					"Account Balance",
					label=self.meta.get_translated_label(fieldname),
					filters=filters,
				)

			return {"label": label, "value": balance, "last_value": prev_balance}
		else:
			if account_type == "Payable":
				label = get_link_to_report(
					"Accounts Payable",
					label=self.meta.get_translated_label(fieldname),
					filters={"report_date": self.future_to_date, "company": self.company},
				)
			elif account_type == "Receivable":
				label = get_link_to_report(
					"Accounts Receivable",
					label=self.meta.get_translated_label(fieldname),
					filters={"report_date": self.future_to_date, "company": self.company},
				)
			else:
				label = self.meta.get_translated_label(fieldname)

			return {"label": label, "value": balance, "last_value": prev_balance, "count": count}

	def get_roots(self, root_type):
		return [
			d.name
			for d in frappe.db.get_all(
				"Account",
				filters={
					"root_type": root_type.title(),
					"company": self.company,
					"is_group": 1,
					"parent_account": ["in", ("", None)],
				},
			)
		]

	def get_root_type_accounts(self, root_type):
		if root_type not in self._accounts:
			self._accounts[root_type] = [
				d.name
				for d in frappe.db.get_all(
					"Account",
					filters={"root_type": root_type.title(), "company": self.company, "is_group": 0},
				)
			]
		return self._accounts[root_type]

	def get_purchase_order(self):
		return self.get_summary_of_doc("Purchase Order", "purchase_order")

	def get_sales_order(self):
		return self.get_summary_of_doc("Sales Order", "sales_order")

	def get_pending_purchase_orders(self):
		return self.get_summary_of_pending("Purchase Order", "pending_purchase_orders", "per_received")

	def get_pending_sales_orders(self):
		return self.get_summary_of_pending("Sales Order", "pending_sales_orders", "per_delivered")

	def get_sales_invoice(self):
		return self.get_summary_of_doc("Sales Invoice", "sales_invoice")

	def get_purchase_invoice(self):
		return self.get_summary_of_doc("Purchase Invoice", "purchase_invoice")

	def get_new_quotations(self):
		return self.get_summary_of_doc("Quotation", "new_quotations")

	def get_pending_quotations(self):
		return self.get_summary_of_pending_quotations("pending_quotations")

	def get_summary_of_pending(self, doc_type, fieldname, getfield):
		doc = frappe.qb.DocType(doc_type)
		value, count, billed_value, delivered_value = (
			frappe.qb.from_(doc)
			.select(
				IfNull(Sum(doc.base_grand_total), 0),
				Count("*"),
				IfNull(Sum(doc.base_grand_total * doc.per_billed / 100), 0),
				IfNull(Sum(doc.base_grand_total * doc[getfield] / 100), 0),
			)
			.where(
				(doc.transaction_date <= self.future_to_date)
				& (doc.docstatus == 1)
				& doc.status.notin(["Closed", "Cancelled", "Completed"])
				& (doc.company == self.company)
			)
			.run()
		)[0]

		return {
			"label": self.meta.get_translated_label(fieldname),
			"value": value,
			"billed_value": billed_value,
			"delivered_value": delivered_value,
			"count": count,
		}

	def get_summary_of_pending_quotations(self, fieldname):
		quotation = frappe.qb.DocType("Quotation")
		value, count = (
			frappe.qb.from_(quotation)
			.select(IfNull(Sum(quotation.base_grand_total), 0), Count("*"))
			.where(
				(quotation.transaction_date <= self.future_to_date)
				& (quotation.docstatus == 1)
				& (quotation.company == self.company)
				& quotation.status.notin(["Ordered", "Cancelled", "Lost", "Expired"])
			)
			.run()
		)[0]

		last_value = (
			frappe.qb.from_(quotation)
			.select(IfNull(Sum(quotation.base_grand_total), 0))
			.where(
				(quotation.transaction_date <= self.past_to_date)
				& (quotation.docstatus == 1)
				& (quotation.company == self.company)
				& quotation.status.notin(["Ordered", "Cancelled", "Lost"])
				& (quotation.valid_till.isnull() | (quotation.valid_till >= self.past_to_date))
			)
			.run()
		)[0][0]

		label = get_link_to_report(
			"Quotation",
			label=self.meta.get_translated_label(fieldname),
			report_type="Report Builder",
			doctype="Quotation",
			filters={
				"status": [["!=", "Ordered"], ["!=", "Cancelled"], ["!=", "Lost"], ["!=", "Expired"]],
				"docstatus": 1,
				"transaction_date": [["<=", self.future_to_date]],
				"company": self.company,
			},
		)

		return {"label": label, "value": value, "last_value": last_value, "count": count}

	def get_summary_of_doc(self, doc_type, fieldname):
		date_field = (
			"posting_date" if doc_type in ["Sales Invoice", "Purchase Invoice"] else "transaction_date"
		)

		value = flt(self.get_total_on(doc_type, self.future_from_date, self.future_to_date)[0].grand_total)
		count = self.get_total_on(doc_type, self.future_from_date, self.future_to_date)[0].count

		last_value = flt(self.get_total_on(doc_type, self.past_from_date, self.past_to_date)[0].grand_total)

		filters = {
			date_field: [[">=", self.future_from_date], ["<=", self.future_to_date]],
			"docstatus": 1,
			"status": [["!=", "Cancelled"]],
			"company": self.company,
		}

		label = get_link_to_report(
			doc_type,
			label=self.meta.get_translated_label(fieldname),
			report_type="Report Builder",
			filters=filters,
			doctype=doc_type,
		)

		return {"label": label, "value": value, "last_value": last_value, "count": count}

	def get_total_on(self, doc_type, from_date, to_date):
		date_field = (
			"posting_date" if doc_type in ["Sales Invoice", "Purchase Invoice"] else "transaction_date"
		)

		return frappe.get_all(
			doc_type,
			filters={
				date_field: ["between", (from_date, to_date)],
				"docstatus": 1,
				"status": ["not in", ("Cancelled")],
				"company": self.company,
			},
			fields=[{"COUNT": "*", "as": "count"}, {"SUM": "base_grand_total", "as": "grand_total"}],
		)

	def get_from_to_date(self):
		today = now_datetime().date()

		# decide from date based on email digest frequency
		if self.frequency == "Daily":
			# from date, to_date is yesterday
			from_date = to_date = today - timedelta(days=1)
		elif self.frequency == "Weekly":
			# from date is the previous week's monday
			from_date = today - timedelta(days=today.weekday(), weeks=1)

			# to date is sunday i.e. the previous day
			to_date = from_date + timedelta(days=6)
		else:
			# from date is the 1st day of the previous month
			from_date = today - relativedelta(days=today.day - 1, months=1)
			# to date is the last day of the previous month
			to_date = today - relativedelta(days=today.day)

		return from_date, to_date

	def set_dates(self):
		self.future_from_date, self.future_to_date = self.from_date, self.to_date

		# decide from date based on email digest frequency
		if self.frequency == "Daily":
			self.past_from_date = self.past_to_date = self.future_from_date - relativedelta(days=1)

		elif self.frequency == "Weekly":
			self.past_from_date = self.future_from_date - relativedelta(weeks=1)
			self.past_to_date = self.future_from_date - relativedelta(days=1)
		else:
			self.past_from_date = self.future_from_date - relativedelta(months=1)
			self.past_to_date = self.future_from_date - relativedelta(days=1)

	def get_next_sending(self):
		from_date, to_date = self.get_from_to_date()

		send_date = to_date + timedelta(days=1)

		if self.frequency == "Daily":
			next_send_date = send_date + timedelta(days=1)
		elif self.frequency == "Weekly":
			next_send_date = send_date + timedelta(weeks=1)
		else:
			next_send_date = send_date + relativedelta(months=1)
		self.next_send = formatdate(next_send_date) + " at midnight"

		return send_date

	def onload(self):
		self.get_next_sending()

	def fmt_money(self, value, absol=True):
		if absol:
			return fmt_money(abs(value), currency=self.currency)
		else:
			return fmt_money(value, currency=self.currency)

	def get_purchase_orders_items_overdue_list(self):
		if not frappe.has_permission("Purchase Order", "read"):
			return frappe._dict()

		po = frappe.qb.DocType("Purchase Order")
		poi = frappe.qb.DocType("Purchase Order Item")

		query = (
			frappe.qb.get_query("Purchase Order", fields=["name"], ignore_permissions=False)
			.select(
				poi.parent,
				poi.schedule_date,
				poi.item_code,
				poi.received_qty,
				(poi.qty - poi.received_qty).as_("missing_qty"),
				poi.rate,
				poi.amount,
				po.currency,
			)
			.inner_join(poi)
			.on(po.name == poi.parent)
			.where(po.status != "Closed")
			.where(poi.docstatus == 1)
			.where(poi.schedule_date < today())
			.where(poi.received_qty < poi.qty)
			.where(po.company == self.company)
			.orderby(poi.parent, order=frappe.qb.desc)
			.orderby(poi.idx)
		)

		items_by_parent = frappe._dict()

		for row in query.run(as_dict=True):
			row.link = get_url_to_form("Purchase Order", row.parent)
			row.rate = fmt_money(row.rate, 2, row.currency)
			row.amount = fmt_money(row.amount, 2, row.currency)

			items_by_parent.setdefault(row.parent, []).append(row)

		return items_by_parent


def send():
	now_date = now_datetime().date()

	for ed in frappe.get_all(
		"Email Digest", filters={"enabled": 1, "docstatus": ["<", 2]}, fields=["name"], as_list=True
	):
		frappe.db.savepoint("email_digest")
		try:
			ed_obj = frappe.get_doc("Email Digest", ed[0])
			if now_date == ed_obj.get_next_sending():
				ed_obj._send(continue_on_error=True)
		except Exception:
			frappe.db.rollback(save_point="email_digest")
			frappe.log_error(title=f"Email Digest failed: {ed[0]}")


@frappe.whitelist()
def get_digest_msg(name: str):
	email_digest = frappe.get_doc("Email Digest", name)
	email_digest.check_permission()
	return email_digest.get_msg_html()


def get_incomes_expenses_for_period(account, from_date, to_date):
	"""Get amounts for current and past periods"""
	fiscal_year = get_digest_fiscal_year(to_date)
	if not fiscal_year:
		return 0.0

	val = 0.0
	balance_on_to_date = get_balance_on(account, date=to_date)
	balance_before_from_date = get_balance_on(account, date=from_date - timedelta(days=1))

	fy_start_date = fiscal_year[1]

	if from_date == fy_start_date:
		val = balance_on_to_date
	elif from_date > fy_start_date:
		val = balance_on_to_date - balance_before_from_date
	else:
		last_year_closing_balance = get_balance_on(account, date=fy_start_date - timedelta(days=1))
		val = balance_on_to_date + (last_year_closing_balance - balance_before_from_date)

	return val


def get_count_for_period(account, fieldname, from_date, to_date):
	fiscal_year = get_digest_fiscal_year(to_date)
	if not fiscal_year:
		return 0.0
	count = 0.0
	count_on_to_date = get_count_on(account, fieldname, to_date)
	count_before_from_date = get_count_on(account, fieldname, from_date - timedelta(days=1))

	fy_start_date = fiscal_year[1]
	if from_date == fy_start_date:
		count = count_on_to_date
	elif from_date > fy_start_date:
		count = count_on_to_date - count_before_from_date
	else:
		last_year_closing_count = get_count_on(account, fieldname, fy_start_date - timedelta(days=1))
		count = count_on_to_date + (last_year_closing_count - count_before_from_date)

	return count


def get_digest_fiscal_year(date):
	fiscal_year = get_fiscal_year(date, raise_on_missing=False)
	if fiscal_year:
		return fiscal_year

	years = get_fiscal_years()
	if years and date < min(year.year_start_date for year in years):
		return None
	return get_fiscal_year(date)


def get_future_date_for_calendaer_event(frequency):
	from_date = to_date = today()

	if frequency == "Weekly":
		to_date = add_to_date(from_date, weeks=1)
	elif frequency == "Monthly":
		to_date = add_to_date(from_date, months=1)

	return from_date, to_date
