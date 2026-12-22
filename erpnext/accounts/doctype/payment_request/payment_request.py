import json
from contextlib import contextmanager
from textwrap import dedent

import frappe
from frappe import _
from frappe.core.doctype.communication.email import make
from frappe.email.doctype.email_account.email_account import EmailAccount
from frappe.model.document import Document
from frappe.query_builder.functions import Sum
from frappe.utils import (
	add_to_date,
	cint,
	flt,
	fmt_money,
	get_datetime,
	get_email_address,
	nowdate,
	validate_email_address,
	validate_phone_number,
)

from erpnext import get_company_currency
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_accounting_dimensions,
)
from erpnext.accounts.doctype.bank_account.bank_account import (
	get_default_company_bank_account,
	get_party_bank_account,
)
from erpnext.accounts.doctype.mode_of_payment.mode_of_payment import validate_enabled_mode_of_payment
from erpnext.accounts.doctype.payment_entry.payment_entry import (
	get_orders_of_invoices,
	get_payment_entry,
	get_reference_as_per_payment_terms,
)
from erpnext.accounts.doctype.subscription_plan.subscription_plan import get_plan_rate
from erpnext.accounts.party import find_party_account, get_party_account
from erpnext.accounts.utils import get_account_currency, get_advance_payment_doctypes, get_currency_precision
from erpnext.utilities import payment_app_import_guard

ALLOWED_DOCTYPES_FOR_PAYMENT_REQUEST = [
	"Sales Order",
	"Purchase Order",
	"Sales Invoice",
	"Purchase Invoice",
	"POS Invoice",
	"Fees",
]

PORTAL_PAYABLE_DOCTYPES = ("Sales Order", "Sales Invoice")
PHONE_PROMPT_MINUTES = 2


@contextmanager
def run_as_administrator():
	previous_session = frappe._dict(frappe.session)
	previous_form_dict = frappe.local.form_dict
	# nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser -- gateway callback books the payment, restored in finally
	frappe.set_user("Administrator")
	try:
		yield
	finally:
		# nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser -- gateway callback books the payment, restored in finally
		frappe.set_user(previous_session.user)
		frappe.local.session.update(previous_session)
		frappe.local.form_dict = previous_form_dict


def _get_payment_gateway_controller(*args, **kwargs):
	with payment_app_import_guard():
		from payments.utils import get_payment_gateway_controller

	return get_payment_gateway_controller(*args, **kwargs)


def _is_v2_gateway(payment_gateway):
	"""Check if a payment gateway implements the new PaymentController interface.

	Delegates to payments.utils.is_v2_gateway() which centralizes the v2 detection logic.
	Returns False if payments app is not installed, doesn't have v2 support, or if
	any error occurs during detection (to prevent submission failures).
	"""
	if "payments" not in frappe.get_installed_apps():
		return False

	try:
		# no import guard here, as its "not installed" message would still reach the user
		from payments.utils import is_v2_gateway

		return is_v2_gateway(payment_gateway)
	except (ImportError, frappe.ValidationError):
		# this payments version has no v2 gateways - fall back to v1
		return False
	except Exception as e:
		# Catch-all for any other errors (database errors, misconfigured gateways, etc.)
		# to prevent submission failures - fall back to v1 flow
		frappe.logger().warning(f"Error detecting v2 gateway for '{payment_gateway}': {e}", exc_info=True)
		return False


class PaymentRequest(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.payment_reference.payment_reference import PaymentReference
		from erpnext.accounts.doctype.subscription_plan_detail.subscription_plan_detail import (
			SubscriptionPlanDetail,
		)

		account: DF.ReadOnly | None
		amended_from: DF.Link | None
		bank: DF.Link | None
		bank_account: DF.Link | None
		bank_account_no: DF.ReadOnly | None
		branch_code: DF.ReadOnly | None
		company: DF.Link | None
		cost_center: DF.Link | None
		currency: DF.Link | None
		email_to: DF.Data | None
		failed_reason: DF.Data | None
		grand_total: DF.Currency
		iban: DF.ReadOnly | None
		is_a_subscription: DF.Check
		make_sales_invoice: DF.Check
		message: DF.Text | None
		mode_of_payment: DF.Link | None
		mute_email: DF.Check
		naming_series: DF.Literal["ACC-PRQ-.YYYY.-"]
		outstanding_amount: DF.Currency
		party: DF.DynamicLink | None
		party_account_currency: DF.Link | None
		party_name: DF.Data | None
		party_type: DF.Link | None
		payment_reference: DF.Table[PaymentReference]
		payment_request_type: DF.Literal["Outward", "Inward"]
		print_format: DF.Link | None
		project: DF.Link | None
		reference_doctype: DF.Link | None
		reference_name: DF.DynamicLink | None
		status: DF.Literal[
			"",
			"Draft",
			"Requested",
			"Initiated",
			"Partially Paid",
			"Payment Ordered",
			"Paid",
			"Failed",
			"Cancelled",
		]
		subject: DF.Data | None
		subscription_plans: DF.Table[SubscriptionPlanDetail]
		swift_number: DF.ReadOnly | None
		transaction_date: DF.Date | None
	# end: auto-generated types

	def onload(self):
		self.set_onload("payment_email_sent", self.is_payment_email_sent())

	def on_discard(self):
		self.db_set("status", "Cancelled")

	def validate(self):
		validate_enabled_mode_of_payment(self.mode_of_payment)
		if self.get("__islocal"):
			self.status = "Draft"
		self.validate_reference_document()
		self.payment_request_type = get_payment_request_type(self.reference_doctype)
		ref_doc = frappe.get_doc(self.reference_doctype, self.reference_name)
		if not self.flags.portal_payment:
			ref_doc.check_permission("read")
		self.validate_reference_company(ref_doc)
		self.validate_party(ref_doc)
		self.validate_payment_route()
		self.validate_payment_destination()
		self.validate_payment_account()
		self.validate_bank_account()
		self.validate_print_format()
		self.validate_against_payment_reference()
		self.validate_payment_request_amount(ref_doc)
		self.validate_subscription_details()

	def validate_payment_route(self):
		if not self.meta.has_field("payment_gateway"):
			return

		# a gateway only collects money, and the other fields are hidden and unused without one
		if self.payment_request_type == "Outward" or not self.get("payment_gateway"):
			for field in ("payment_gateway", "payment_account", "payment_channel", "phone_number"):
				self.set(field, None)
			return

		if self.bank_account:
			frappe.throw(
				_("Select either a Bank Account or a Payment Gateway, not both."),
				title=_("Choose One Payment Route"),
			)

		if self.get("payment_channel") == "Phone" and not self.get("phone_number"):
			frappe.throw(
				_("Set the Phone Number the payment prompt is sent to."), title=_("Phone Number Required")
			)

	def validate_payment_destination(self):
		# a submitted request asks the customer to pay, so it must say where
		if (
			self.docstatus != 1
			or self.payment_request_type != "Inward"
			or self.bank_account
			or self.get("payment_gateway")
		):
			return

		if self.meta.has_field("payment_gateway"):
			message = _(
				"Select the company Bank Account the customer pays into, or the Payment Gateway they pay through."
			)
		else:
			message = _("Select the company Bank Account the customer pays into.")
		frappe.throw(message, title=_("Payment Details Missing"))

	def validate_payment_account(self):
		if not self.get("payment_gateway") or not self.get("payment_account"):
			return

		# old drafts keep their gateway values after payments is uninstalled
		if "payments" not in frappe.get_installed_apps():
			return

		if not frappe.db.exists(
			"Payment Gateway Account",
			{
				"parent": self.payment_gateway,
				"parenttype": "Payment Gateway",
				"company": self.company,
				"payment_account": self.payment_account,
			},
		):
			frappe.throw(
				_("Payment Account {0} is not configured under Payment Gateway {1} for company {2}").format(
					self.payment_account, self.payment_gateway, self.company
				)
			)

	def validate_party(self, ref_doc):
		if not self.party_type:
			return

		party_field = frappe.scrub(self.party_type)
		if not ref_doc.meta.has_field(party_field):
			frappe.throw(
				_("Party Type {0} is not valid for {1} {2}").format(
					frappe.bold(_(self.party_type)),
					_(self.reference_doctype),
					frappe.bold(self.reference_name),
				),
				title=_("Invalid Party Type"),
			)

		if self.party and self.party != ref_doc.get(party_field):
			frappe.throw(
				_("{0} {1} is not the {0} of {2} {3}").format(
					_(self.party_type),
					frappe.bold(self.party),
					_(self.reference_doctype),
					frappe.bold(self.reference_name),
				),
				title=_("Invalid Party"),
			)

	def validate_bank_account(self):
		if not self.bank_account:
			return

		bank_account = frappe.get_cached_value(
			"Bank Account",
			self.bank_account,
			["disabled", "is_company_account", "company", "party_type", "party"],
			as_dict=True,
		)
		if not bank_account or bank_account.disabled:
			frappe.throw(_("Bank Account {0} is missing or disabled").format(self.bank_account))

		# inward names the company account the party pays into, outward the party's account we pay to
		if self.payment_request_type == "Inward":
			if not bank_account.is_company_account or bank_account.company != self.company:
				frappe.throw(
					_("Bank Account {0} is not a bank account of Company {1}").format(
						frappe.bold(self.bank_account), frappe.bold(self.company)
					)
				)
		elif (
			bank_account.is_company_account
			or not self.party
			or bank_account.party_type != self.party_type
			or bank_account.party != self.party
		):
			frappe.throw(
				_("Bank Account {0} is not a bank account of {1} {2}").format(
					frappe.bold(self.bank_account), _(self.party_type), frappe.bold(self.party)
				)
			)

	def validate_against_payment_reference(self):
		if not self.payment_reference:
			return

		expected = sum(flt(r.amount) for r in self.payment_reference)
		if flt(expected, self.precision("grand_total")) != flt(self.grand_total):
			frappe.throw(_("Grand Total must match sum of Payment References"))

		seen = set()
		for r in self.payment_reference:
			if not r.payment_schedule:
				continue  # legacy mode → skip

			if r.payment_schedule in seen:
				frappe.throw(_("Duplicate Payment Schedule selected"))

			seen.add(r.payment_schedule)

	def validate_reference_document(self):
		if not self.reference_doctype or not self.reference_name:
			frappe.throw(_("To create a Payment Request reference document is required"))

		if self.reference_doctype not in ALLOWED_DOCTYPES_FOR_PAYMENT_REQUEST:
			frappe.throw(
				_("Payment Requests cannot be created against: {0}").format(
					frappe.bold(self.reference_doctype)
				)
			)

	def validate_print_format(self):
		if not self.print_format:
			return

		if frappe.db.get_value("Print Format", self.print_format, "doc_type") != self.reference_doctype:
			frappe.throw(
				_("Print Format {0} is not valid for {1}").format(
					frappe.bold(self.print_format), _(self.reference_doctype)
				),
				title=_("Invalid Print Format"),
			)

	def validate_reference_company(self, ref_doc):
		if self.company != ref_doc.company:
			frappe.throw(
				_("Company {0} does not match the company {1} of {2} {3}").format(
					frappe.bold(self.company),
					frappe.bold(ref_doc.company),
					_(self.reference_doctype),
					frappe.bold(self.reference_name),
				),
				title=_("Invalid Company"),
			)

	def validate_payment_request_amount(self, ref_doc):
		if self.grand_total == 0:
			frappe.throw(
				_("{0} cannot be zero").format(self.get_label_from_fieldname("grand_total")),
				title=_("Invalid Amount"),
			)

		if not hasattr(ref_doc, "order_type") or ref_doc.order_type != "Shopping Cart":
			ref_amount = get_amount(ref_doc, self.get("payment_account"))
			if not ref_amount:
				frappe.throw(_("Payment Entry is already created"))

			existing_payment_request_amount = flt(get_existing_payment_request_amount(ref_doc))

			if (
				flt(
					existing_payment_request_amount + flt(self.grand_total, self.precision("grand_total")),
					get_currency_precision(),
				)
				> ref_amount
			):
				frappe.throw(
					_("Total Payment Request amount cannot be greater than {0} amount").format(
						self.reference_doctype
					)
				)

	def validate_subscription_details(self):
		# only a gateway charges the plans
		if self.payment_request_type == "Outward" or not self.get("payment_gateway"):
			self.is_a_subscription = 0
			self.set("subscription_plans", [])
			return

		if not self.is_a_subscription:
			return

		amount = 0
		for subscription_plan in self.subscription_plans:
			plan_account = frappe.db.get_value(
				"Subscription Plan", subscription_plan.plan, ["payment_gateway", "payment_account"]
			)
			if plan_account != (self.payment_gateway, self.payment_account):
				frappe.throw(
					_(
						"The payment gateway account in plan {0} is different from the payment gateway account in this payment request"
					).format(subscription_plan.plan)
				)

			amount += get_plan_rate(subscription_plan.plan, quantity=subscription_plan.qty)

		if amount != self.grand_total:
			frappe.msgprint(
				_(
					"The amount of {0} set in this payment request is different from the calculated amount of all payment plans: {1}. Make sure this is correct before submitting the document."
				).format(self.grand_total, amount)
			)

	def before_submit(self):
		self.outstanding_amount = get_requested_amount_in_party_account_currency(self)

		if self.payment_request_type == "Outward":
			self.status = "Initiated"
		elif self.payment_request_type == "Inward":
			self.status = "Requested"

		if self.payment_request_type == "Inward" and self.get("payment_gateway"):
			if _is_v2_gateway(self.payment_gateway):
				# New PaymentController flow (v2 gateways)
				self._process_v2_gateway()
			elif self.payment_channel == "Phone":
				# Legacy v1 phone payment - phone payments do not generate email/link
				# communications as the payment is initiated directly via phone channel
				self.request_phone_payment()
			else:
				# Legacy v1 URL payment
				self.set_payment_request_url()

	def send_email_on_submit(self):
		if (
			self.payment_request_type != "Inward"
			# a v1 phone gateway prompts the phone instead
			or (self.get("payment_channel") == "Phone" and not _is_v2_gateway(self.payment_gateway))
			or self.mute_email
			or self.flags.mute_email
		):
			return

		# an email problem must not stop the request, it can be sent again from the form
		if problem := self.get_email_problem():
			frappe.msgprint(
				_("The payment email was not sent. {0}").format(problem),
				title=_("Payment Email Not Sent"),
				indicator="orange",
			)
			return

		self.send_email()
		self.make_communication_entry()

	def refresh_bank_details(self):
		# copied on save, so a Bank Account completed after submit would otherwise never reach the email
		if self.bank_account and not self.get("payment_gateway"):
			fields = ("bank", "bank_account_no", "iban", "branch_code")
			details = frappe.db.get_value("Bank Account", self.bank_account, fields, as_dict=True)
			details.swift_number = frappe.db.get_value("Bank", details.bank, "swift_number")
			self.db_set(details)

	def get_bank_details_problem(self) -> str | None:
		if not self.bank_account:
			return _("Select the company Bank Account the customer should pay into.")

		if not (self.bank_account_no or self.iban):
			return _("Set the Bank Account No or IBAN on Bank Account {0}.").format(
				frappe.bold(self.bank_account)
			)

	def on_submit(self):
		self.update_reference_advance_payment_status()
		# sent once the request is saved, as mailing checks permission on the saved request
		self.send_email_on_submit()

	def _process_v2_gateway(self):
		"""Process payment using the new PaymentController interface (v2 gateways)."""
		tx_data = self.get_tx_data()
		with payment_app_import_guard():
			from payments.controllers import PaymentController

			try:
				_controller, psl_name = PaymentController.initiate(tx_data, self.payment_gateway)
			except Exception as e:
				# Log full exception for debugging, show generic message to user
				frappe.log_error(
					title=_("Payment Initialization Failed"),
					message=f"Gateway: {self.payment_gateway}, Error: {e}\n{frappe.get_traceback()}",
				)
				frappe.throw(
					_("Failed to initiate payment with {0}. Please try again or contact support.").format(
						self.payment_gateway
					),
					title=_("Payment Initialization Failed"),
				)
			if not psl_name:
				frappe.throw(
					_("Payment gateway {0} failed to create a payment session").format(self.payment_gateway),
					title=_("Payment Initialization Failed"),
				)
			self.payment_url = PaymentController.get_payment_url(psl_name)
			# Store PSL reference for debugging and reconciliation
			# (payment_session_log field added by payments app as custom field)
			if hasattr(self, "payment_session_log"):
				self.payment_session_log = psl_name

	def get_tx_data(self):
		"""Prepare standardized transaction data for PaymentController.

		This method creates the tx_data dict expected by PaymentController.initiate().
		Must match the TxData dataclass fields from payments.types.

		Note on reference fields:
		    reference_doctype/reference_docname point to this Payment Request (the wrapper),
		    not the underlying business document (Sales Invoice, etc.). This is intentional
		    because Payment Request handles callbacks, reconciliation, and status updates.
		    The business document reference is available via self.reference_doctype/reference_name.
		"""
		payer_contact, payer_address = self._get_party_contact_and_address()

		return frappe._dict(
			{
				"amount": self.get_request_amount(),
				"currency": self.currency,
				"reference_doctype": self.doctype,
				"reference_docname": self.name,
				"payer_contact": payer_contact,
				"payer_address": payer_address,
				"loyalty_points": None,
				"discount_amount": None,
			}
		)

	def _get_party_contact_and_address(self):
		"""Get primary contact and address for the party, with only payment-relevant fields.

		Returns minimal data needed for payment processing to avoid exposing
		unnecessary PII to the payment gateway layer.
		"""
		if not (self.party_type and self.party):
			return {}, {}

		# Map party type to field names for primary contact/address
		field_map = {
			"Customer": ("customer_primary_contact", "customer_primary_address"),
			"Supplier": ("supplier_primary_contact", "supplier_primary_address"),
		}
		if self.party_type not in field_map:
			return {}, {}

		contact_field, address_field = field_map[self.party_type]

		# Fetch only the primary contact/address names from party (single query)
		party_data = frappe.get_value(
			self.party_type, self.party, [contact_field, address_field], as_dict=True
		)
		if not party_data:
			return {}, {}

		payer_contact = self._get_contact_fields(party_data.get(contact_field))
		payer_address = self._get_address_fields(party_data.get(address_field))

		return payer_contact, payer_address

	def _get_contact_fields(self, contact_name):
		"""Extract payment-relevant fields from a Contact."""
		if not contact_name:
			return {}

		contact = frappe.get_value(
			"Contact",
			contact_name,
			["first_name", "last_name", "email_id", "phone", "mobile_no"],
			as_dict=True,
		)
		if not contact:
			return {}

		return {
			"first_name": contact.first_name or "",
			"last_name": contact.last_name or "",
			"email_id": contact.email_id or "",
			"email": contact.email_id or "",  # Alias for gateway compatibility
			"phone": contact.phone or contact.mobile_no or "",
		}

	def _get_address_fields(self, address_name):
		"""Extract payment-relevant fields from an Address."""
		if not address_name:
			return {}

		address = frappe.get_value(
			"Address",
			address_name,
			["address_line1", "address_line2", "city", "state", "pincode", "country"],
			as_dict=True,
		)
		if not address:
			return {}

		return {
			"address_line1": address.address_line1 or "",
			"address_line2": address.address_line2 or "",
			"city": address.city or "",
			"state": address.state or "",
			"pincode": address.pincode or "",
			"country": address.country or "",
		}

	def request_phone_payment(self):
		controller = _get_payment_gateway_controller(self.payment_gateway)
		request_amount = self.get_request_amount()
		if request_amount <= 0:
			frappe.throw(_("The customer has already paid this request in full."))

		payment_record = dict(
			reference_doctype="Payment Request",
			reference_docname=self.name,
			payment_reference=self.reference_name,
			request_amount=request_amount,
			# older payments apps dial the sender
			sender=self.phone_number or self.email_to,
			currency=self.currency,
			payment_gateway=self.payment_gateway,
			phone_number=self.phone_number,
		)

		controller.validate_transaction_currency(self.currency)
		controller.request_for_payment(**payment_record)
		# the timeline puts the user's name before this
		self.add_comment(
			"Info",
			_("sent a payment prompt for {0} to {1}").format(
				fmt_money(request_amount, currency=self.currency), self.phone_number or self.email_to
			),
		)

	def get_request_amount(self):
		return flt(self.grand_total - self.get_amount_paid_on_prompts(), self.precision("grand_total"))

	def get_amount_paid_on_prompts(self) -> float:
		data_of_completed_requests = frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": self.doctype,
				"reference_docname": self.name,
				"status": "Completed",
				# a deleted request's number is used again, and its prompts are not for this one
				"creation": [">=", self.creation],
			},
			pluck="data",
		)

		return sum(flt(json.loads(d).get("request_amount")) for d in data_of_completed_requests)

	def before_cancel(self):
		self.check_if_phone_payment_is_unrecorded()

	def on_cancel(self):
		self.check_if_payment_entry_exists()
		self.set_as_cancelled()
		self.update_reference_advance_payment_status()

	def make_invoice(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice

		si = make_sales_invoice(self.reference_name, ignore_permissions=True)
		si.allocate_advances_automatically = True
		si = si.insert(ignore_permissions=True)
		si.submit()

	def payment_gateway_validation(self):
		messages = frappe.get_message_log()
		try:
			controller = _get_payment_gateway_controller(self.payment_gateway)
			if hasattr(controller, "on_payment_request_submission"):
				return controller.on_payment_request_submission(self)
			else:
				return True
		except Exception:
			frappe.log_error(
				title=f"Payment Gateway validation failed: {self.payment_gateway}",
				reference_doctype=self.doctype,
				reference_name=self.name,
			)
			if not (self.mute_email or self.flags.mute_email):
				# an error message here would hide the email warning shown on submit
				frappe.local.message_log = messages
			return False

	def set_payment_request_url(self):
		if self.payment_account and self.payment_gateway and self.payment_gateway_validation():
			self.payment_url = self.get_payment_url()

	def get_payment_url(self):
		if self.reference_doctype != "Fees":
			data = frappe.db.get_value(
				self.reference_doctype, self.reference_name, ["company", "customer_name"], as_dict=1
			)
		else:
			data = frappe.db.get_value(
				self.reference_doctype, self.reference_name, ["student_name"], as_dict=1
			)
			data.update({"company": frappe.defaults.get_defaults().company})

		controller = _get_payment_gateway_controller(self.get("payment_gateway"))
		controller.validate_transaction_currency(self.currency)

		if hasattr(controller, "validate_minimum_transaction_amount"):
			controller.validate_minimum_transaction_amount(self.currency, self.grand_total)

		return controller.get_payment_url(
			**{
				"amount": flt(self.grand_total, self.precision("grand_total")),
				"title": data.company,
				"description": self.subject,
				"reference_doctype": "Payment Request",
				"reference_docname": self.name,
				"payer_email": self.email_to or get_email_address(),
				"payer_name": data.customer_name,
				"order_id": self.name,
				"currency": self.currency,
				"payment_gateway": self.payment_gateway,
			}
		)

	def on_payment_authorized(self, status: str | None = None):
		if status in ("Authorized", "Completed") and self.status != "Paid":
			self.set_as_paid()

	def set_as_paid(self):
		# a gateway can confirm the same payment twice at once, so the second waits here for the first
		if frappe.db.get_value(self.doctype, self.name, "status", for_update=True) == "Paid":
			return

		if self.is_payment_recorded_on_invoice():
			self.db_set({"status": "Paid", "outstanding_amount": 0})
			return

		with run_as_administrator():
			payment_entry = self.create_payment_entry()
			if self.make_sales_invoice:
				self.make_invoice()

		return payment_entry

	def is_payment_recorded_on_invoice(self) -> bool:
		# a POS sale carries its phone payment on the invoice itself, a Payment Entry would count it twice
		if self.get("payment_channel") != "Phone":
			return False
		if self.reference_doctype == "POS Invoice":
			return True

		return self.reference_doctype == "Sales Invoice" and bool(
			frappe.db.exists(
				"Sales Invoice Payment",
				{
					"parenttype": "Sales Invoice",
					"parent": self.reference_name,
					"type": "Phone",
					"account": self.payment_account,
				},
			)
		)

	def create_payment_entry(self, submit=True):
		"""create entry"""
		frappe.flags.ignore_account_permission = True

		ref_doc = frappe.get_doc(self.reference_doctype, self.reference_name)

		if self.reference_doctype in ["Sales Invoice", "POS Invoice"]:
			party_account = ref_doc.debit_to
		elif self.reference_doctype == "Purchase Invoice":
			party_account = ref_doc.credit_to
		else:
			party_account = get_party_account("Customer", ref_doc.get("customer"), ref_doc.company)

		party_account_currency = (
			self.get("party_account_currency")
			or ref_doc.get("party_account_currency")
			or get_account_currency(party_account)
		)

		# only an inward request goes through a gateway and is paid into its account
		bank_account = self.get("payment_account") if self.payment_request_type == "Inward" else None
		paid_into_request_account = (
			not bank_account and self.payment_request_type == "Inward" and bool(self.account)
		)
		if paid_into_request_account:
			bank_account = self.account

		bank_amount = None
		if (
			party_account_currency == ref_doc.company_currency
			and party_account_currency != self.currency
			and (not bank_account or get_account_currency(bank_account) == self.currency)
		):
			exchange_rate = ref_doc.get("conversion_rate")
			# Keep the request-currency amount based on the rate used for the reference document.
			bank_amount = flt(self.outstanding_amount / exchange_rate, self.precision("grand_total"))

		# The Payment Request outstanding amount is in the party account currency.
		payment_entry = get_payment_entry(
			self.reference_doctype,
			self.reference_name,
			party_amount=self.outstanding_amount,
			bank_account=bank_account,
			bank_amount=bank_amount,
			created_from_payment_request=True,
		)
		if paid_into_request_account:
			# get_payment_entry sets the company's default Bank Account, not the one the request names
			payment_entry.bank_account = self.bank_account
			payment_entry.set_bank_account_data()
		elif self.payment_request_type == "Outward" and self.bank_account:
			# get_payment_entry sets the party's default Bank Account, not the one the request names
			payment_entry.party_bank_account = self.bank_account

		self.set_requested_terms(payment_entry, ref_doc)
		payment_entry.set_missing_ref_details(force=True)

		payment_entry.update(
			{
				"mode_of_payment": self.mode_of_payment or payment_entry.mode_of_payment,
				"reference_no": self.name,  # to prevent validation error
				"reference_date": nowdate(),
				"remarks": f"Payment Entry against {self.reference_doctype} {self.reference_name} via Payment Request {self.name}",
			}
		)

		# Allocate payment_request for each reference in payment_entry (Payment Term can splits the row)
		self._allocate_payment_request_to_pe_references(references=payment_entry.references)

		# Update dimensions
		payment_entry.update(
			{
				"cost_center": self.get("cost_center"),
				"project": self.get("project"),
			}
		)

		# Update 'Paid Amount' on Forex transactions
		if self.currency != ref_doc.company_currency:
			if (
				self.payment_request_type == "Outward"
				and payment_entry.paid_from_account_currency == ref_doc.company_currency
				and payment_entry.paid_from_account_currency != payment_entry.paid_to_account_currency
			):
				payment_entry.paid_amount = payment_entry.base_paid_amount = (
					payment_entry.target_exchange_rate * payment_entry.received_amount
				)

		for dimension in get_accounting_dimensions():
			payment_entry.update({dimension: self.get(dimension)})

		if submit:
			payment_entry.insert(ignore_permissions=True)
			payment_entry.submit()

		return payment_entry

	@frappe.whitelist(methods=["POST"])
	def resend_payment_email(self):
		# the caller can supply this document's values, so only the saved ones are trusted
		self.reload()
		self.check_permission("email")
		frappe.has_permission(self.reference_doctype, "read", self.reference_name, throw=True)

		if not (
			self.docstatus == 1
			and self.payment_request_type == "Inward"
			and self.get("payment_channel") != "Phone"
			and self.status not in ["Initiated", "Paid"]
		):
			frappe.throw(_("Payment Link couldn't be sent."))

		self.refresh_bank_details()
		if problem := self.get_email_problem():
			frappe.throw(problem, title=_("Payment Email Not Sent"))

		self.send_email()

	@frappe.whitelist(methods=["POST"])
	def resend_payment_prompt(self):
		# reads before this lock miss a prompt another resend just sent, so start a new transaction
		if not frappe.in_test:
			frappe.db.commit()  # nosemgrep
		frappe.db.get_value(self.doctype, self.name, "name", for_update=True)
		# the caller can supply this document's values, so only the saved ones are trusted
		self.reload()
		self.check_permission("email")
		frappe.has_permission(self.reference_doctype, "read", self.reference_name, throw=True)

		if (
			self.docstatus != 1
			or self.status != "Requested"
			or self.get("payment_channel") != "Phone"
			or _is_v2_gateway(self.payment_gateway)
		):
			frappe.throw(_("Only an unpaid phone request can be sent again."))

		if self.get_request_amount() <= 0:
			# the customer paid but recording it failed, so asking again would charge them twice
			self.set_as_paid()
			frappe.msgprint(_("The customer had already paid. The payment is now recorded."), alert=True)
			return

		if not self.phone_number:
			frappe.throw(_("Set the Phone Number the payment prompt is sent to."))

		self.validate_no_open_prompt()
		self.request_phone_payment()
		frappe.msgprint(_("Payment prompt sent to {0}").format(self.phone_number), alert=True)

	def validate_no_open_prompt(self):
		# an unanswered prompt stays on the phone for a while, and the customer could pay both
		if frappe.db.exists(
			"Integration Request",
			{
				"reference_doctype": self.doctype,
				"reference_docname": self.name,
				"status": "Queued",
				"creation": [
					">=",
					max(get_datetime(self.creation), add_to_date(None, minutes=-PHONE_PROMPT_MINUTES)),
				],
			},
		):
			frappe.throw(
				_(
					"The customer can still answer the last prompt. Try again {0} minutes after it was sent."
				).format(PHONE_PROMPT_MINUTES),
				title=_("Prompt Still Open"),
			)

	def get_email_problem(self) -> str | None:
		if not frappe.permissions.is_system_user() or not frappe.has_permission(self.doctype, "email", self):
			return _("You don't have permission to email this Payment Request.")

		if not EmailAccount.find_outgoing(match_by_doctype=self.doctype):
			return _("No outgoing Email Account is set up.")

		recipients = [email.strip() for email in (self.email_to or "").split(",") if email.strip()]
		if not recipients or not all(validate_email_address(email) for email in recipients):
			return _("{0} has an invalid email address.").format(frappe.bold(_("To")))

		if self.get("payment_gateway"):
			# a gateway that charges a saved mandate, or fails, gives no link
			if not self.payment_url:
				return _("The payment gateway gave no payment link.")
		elif problem := self.get_bank_details_problem():
			return problem

		if not self.subject:
			return _("The subject is empty.")

		if not self.message:
			return _("The message is empty.")

	def send_email(self):
		"""send email with payment link or bank details"""
		# sent from the company's account and logged on this request, where its delivery status shows
		email_account = EmailAccount.find_outgoing(match_by_doctype=self.doctype)
		make(
			doctype=self.doctype,
			name=self.name,
			sender=email_account.default_sender if email_account else None,
			content=self.get_message(),
			subject=self.subject,
			recipients=self.email_to,
			send_email=True,
			attachments=[
				frappe.attach_print(
					self.reference_doctype,
					self.reference_name,
					file_name=self.reference_name,
					print_format=self.print_format,
				)
			],
		)

	def is_payment_email_sent(self) -> bool:
		delivery_statuses = frappe.get_all(
			"Communication",
			filters={
				"reference_doctype": self.doctype,
				"reference_name": self.name,
				"communication_medium": "Email",
				"sent_or_received": "Sent",
			},
			pluck="delivery_status",
		)
		return any(status not in ("Error", "Expired") for status in delivery_statuses)

	def get_message(self):
		"""return message with payment gateway link or bank details"""

		context = {
			"doc": frappe.get_doc(self.reference_doctype, self.reference_name),
			"payment_url": self.get("payment_url"),
			"bank_details": self.get_bank_details_html(),
			"payment_request": self,
		}

		return frappe.render_template(self.message, context, restrict_globals=True) if self.message else ""

	def get_bank_details_html(self):
		if self.get("payment_gateway") or not self.bank_account:
			return ""

		details = [
			(_(self.meta.get_label(field)), self.get(field))
			for field in ("bank", "bank_account_no", "iban", "branch_code", "swift_number")
			if self.get(field)
		]
		return frappe.render_template(
			"""<ul>{% for label, value in details %}<li>{{ label }}: {{ value | e }}</li>{% endfor %}</ul>""",
			{"details": details},
		)

	def set_as_cancelled(self):
		self.db_set("status", "Cancelled")

	def check_if_payment_entry_exists(self):
		if self.status == "Paid":
			if get_existing_payment_entry(self.reference_name):
				frappe.throw(_("Payment Entry already exists"), title=_("Error"))

	def check_if_phone_payment_is_unrecorded(self):
		if (
			self.status != "Requested"
			or self.get("payment_channel") != "Phone"
			or self.is_payment_recorded_on_invoice()
			# it was recorded and then cancelled on purpose, as for a refund
			or frappe.db.exists("Payment Entry Reference", {"payment_request": self.name, "docstatus": 2})
		):
			return

		if paid_amount := self.get_amount_paid_on_prompts():
			frappe.throw(
				_(
					"The customer has already paid {0} of this request by phone, but it is not recorded yet. Record it before cancelling, or they could be asked to pay it again."
				).format(frappe.bold(fmt_money(paid_amount, currency=self.currency))),
				title=_("Payment Not Recorded"),
			)

	def make_communication_entry(self):
		"""Make communication entry"""
		comm = frappe.get_doc(
			{
				"doctype": "Communication",
				"subject": self.subject,
				"content": self.get_message(),
				"sent_or_received": "Sent",
				"reference_doctype": self.reference_doctype,
				"reference_name": self.reference_name,
			}
		)
		comm.insert(ignore_permissions=True)

	def create_subscription(self, payment_provider, gateway_controller, data):
		if payment_provider == "stripe":
			with payment_app_import_guard():
				from payments.payment_gateways.stripe_integration import create_stripe_subscription

			return create_stripe_subscription(gateway_controller, data)

	def update_reference_advance_payment_status(self):
		if self.reference_doctype in get_advance_payment_doctypes():
			ref_doc = frappe.get_doc(self.reference_doctype, self.reference_name)
			ref_doc.set_advance_payment_status()

	def set_requested_terms(self, payment_entry, ref_doc):
		if not self.payment_reference or not has_distinct_payment_terms(ref_doc):
			return

		allocated_amount = sum(flt(row.allocated_amount) for row in payment_entry.references)
		references = split_by_payment_terms(
			{
				"reference_doctype": self.reference_doctype,
				"reference_name": self.reference_name,
				"allocated_amount": allocated_amount,
			},
			get_unpaid_terms(ref_doc, payment_entry.party_account_currency),
			{row.payment_term for row in self.payment_reference},
		)
		if is_fully_allocated(references, allocated_amount):
			payment_entry.set("references", references)

	def _allocate_payment_request_to_pe_references(self, references):
		"""
		Allocate the Payment Request to the Payment Entry references based on\n
		    - Allocated Amount.
		    - Outstanding Amount of Payment Request.\n
		Payment Request is doc itself and references are the rows of Payment Entry.
		"""
		if len(references) == 1:
			references[0].payment_request = self.name
			return

		precision = references[0].precision("allocated_amount")
		outstanding_amount = self.outstanding_amount

		# to manage rows
		row_number = 1
		MOVE_TO_NEXT_ROW = 1
		TO_SKIP_NEW_ROW = 2
		NEW_ROW_ADDED = False

		while row_number <= len(references):
			row = references[row_number - 1]

			# update the idx to maintain the order
			row.idx = row_number

			if outstanding_amount == 0:
				if not NEW_ROW_ADDED:
					break

				row_number += MOVE_TO_NEXT_ROW
				continue

			# allocate the payment request to the row
			row.payment_request = self.name

			if row.allocated_amount <= outstanding_amount:
				outstanding_amount = flt(outstanding_amount - row.allocated_amount, precision)
				row_number += MOVE_TO_NEXT_ROW
			else:
				remaining_allocated_amount = flt(row.allocated_amount - outstanding_amount, precision)
				row.allocated_amount = outstanding_amount
				outstanding_amount = 0

				# create a new row without PR for remaining unallocated amount
				new_row = frappe.copy_doc(row)
				references.insert(row_number, new_row)

				# update new row
				new_row.idx = row_number + 1
				new_row.payment_request = None
				new_row.allocated_amount = remaining_allocated_amount

				NEW_ROW_ADDED = True
				row_number += TO_SKIP_NEW_ROW


@frappe.whitelist(methods=["POST"], allow_website_user=True)
def make_payment_request(**args):
	"""Make payment request"""

	args = frappe._dict(args)
	is_portal_payment = args.order_type == "Shopping Cart"
	if is_portal_payment:
		args = get_portal_payment_args(args.dt, args.dn, args.submit_doc, args.loyalty_points)

	if args.dt not in ALLOWED_DOCTYPES_FOR_PAYMENT_REQUEST:
		frappe.throw(_("Payment Requests cannot be created against: {0}").format(frappe.bold(args.dt)))

	if args.dn and not isinstance(args.dn, str):
		frappe.throw(_("Invalid parameter. 'dn' should be of type str"))

	if not is_portal_payment:
		frappe.has_permission("Payment Request", "create", throw=True)
		frappe.has_permission(args.dt, "read", args.dn, throw=True)

	ref_doc = args.ref_doc or frappe.get_doc(args.dt, args.dn)
	if not args.get("company"):
		args.company = ref_doc.company

	args.payment_request_type = get_payment_request_type(args.dt)

	subscription_plans = get_subscription_plans(ref_doc.doctype, ref_doc.name)
	gateway_account = get_request_gateway_account(args, ref_doc, subscription_plans)
	# the portal can only send the customer to a payment link
	if is_portal_payment and not gateway_account.get("parent"):
		frappe.throw(
			_("Online payment isn't available for this order. Please contact {0}.").format(ref_doc.company),
			title=_("Payment Not Available"),
		)

	selected_payment_schedules = (
		get_selected_payment_schedules(ref_doc, frappe.parse_json(args.get("schedules")))
		if args.get("schedules")
		else []
	)

	if selected_payment_schedules and is_paid_outside_schedule(ref_doc):
		frappe.throw(
			_(
				"Payment Schedule based Payment Requests cannot be created because a Payment Entry without payment terms already exists for this document."
			)
		)

	payment_reference = []
	if selected_payment_schedules:
		validate_schedules_not_requested(ref_doc, selected_payment_schedules)
		payment_reference = set_payment_references(selected_payment_schedules)

	# Determine grand_total
	if selected_payment_schedules:
		grand_total = sum(row.get("payment_amount") for row in selected_payment_schedules)
	else:
		grand_total = get_amount(ref_doc, gateway_account.get("payment_account"))

	if not grand_total:
		frappe.throw(_("Payment Entry is already created"))

	loyalty_points = cint(args.loyalty_points) if ref_doc.doctype == "Sales Order" else 0
	if loyalty_points:
		loyalty_amount = apply_loyalty_points(ref_doc, loyalty_points, ignore_permissions=is_portal_payment)
		# points are valued in company currency, the request is in the currency of the order
		grand_total -= flt(loyalty_amount / flt(ref_doc.conversion_rate or 1), get_currency_precision())
	# fetches existing payment request `grand_total` amount
	existing_payment_request_amount = get_existing_payment_request_amount(ref_doc)

	def validate_and_calculate_grand_total(grand_total, existing_payment_request_amount):
		grand_total = flt(grand_total - existing_payment_request_amount, get_currency_precision())
		if grand_total <= 0:
			frappe.throw(_("Payment Request is already created"))
		return grand_total

	if existing_payment_request_amount:
		if args.order_type == "Shopping Cart":
			# If Payment Request is in an advanced stage, then create for remaining amount.
			if get_existing_payment_request_amount(
				ref_doc, ["Initiated", "Partially Paid", "Payment Ordered", "Paid"]
			):
				grand_total = validate_and_calculate_grand_total(grand_total, existing_payment_request_amount)
			else:
				# If PR's are processed, cancel all of them.
				cancel_old_payment_requests(
					ref_doc.doctype, ref_doc.name, ignore_permissions=is_portal_payment
				)
		elif not selected_payment_schedules:
			grand_total = validate_and_calculate_grand_total(grand_total, existing_payment_request_amount)
	# a portal payer must not pay through a draft prepared by staff
	draft_payment_request = not is_portal_payment and frappe.db.get_value(
		"Payment Request",
		{"reference_doctype": ref_doc.doctype, "reference_name": ref_doc.name, "docstatus": 0},
	)

	if draft_payment_request:
		pr = frappe.get_doc("Payment Request", draft_payment_request)

		if selected_payment_schedules:
			apply_payment_references(pr, payment_reference)
			pr.save()

	else:
		party_type = args.get("party_type") or (
			"Supplier" if ref_doc.doctype in ["Purchase Order", "Purchase Invoice"] else "Customer"
		)
		party_field = frappe.scrub(party_type)
		party = ref_doc.get(party_field)
		pr = frappe.new_doc("Payment Request")

		party_account_currency = ref_doc.get("party_account_currency")

		if not party_account_currency:
			find_account = find_party_account if is_portal_payment else get_party_account
			party_account = find_account(party_type, party, ref_doc.company)
			party_account_currency = get_account_currency(party_account)

		pr.update(
			{
				"payment_gateway": gateway_account.get("parent"),
				"payment_account": gateway_account.get("payment_account"),
				"payment_channel": gateway_account.get("payment_channel"),
				"payment_request_type": args.get("payment_request_type"),
				"currency": ref_doc.currency,
				"party_account_currency": party_account_currency,
				"grand_total": grand_total,
				"mode_of_payment": args.mode_of_payment or ref_doc.get("mode_of_payment"),
				# left empty rather than emailing the staff member who made the document
				"email_to": args.recipient_id or ref_doc.get("contact_email"),
				"subject": _("Payment Request for {0}").format(args.dn),
				"message": gateway_account.get("message")
				or get_default_message(gateway_account.get("parent")),
				"reference_doctype": ref_doc.doctype,
				"reference_name": ref_doc.name,
				"company": ref_doc.get("company"),
				"party_type": party_type,
				"party": party,
				"bank_account": get_request_bank_account(args, ref_doc, party_type, party, gateway_account),
				"party_name": ref_doc.get(f"{party_field}_name"),
				"make_sales_invoice": ref_doc.doctype == "Sales Order"
				and (
					args.make_sales_invoice  # new standard
					or is_unbilled_shopping_cart_order(args, ref_doc)  # compat for webshop app
				),
				"mute_email": (
					args.mute_email  # new standard
					or args.order_type == "Shopping Cart"  # compat for webshop app
					or gateway_account.get("payment_channel", "Email") != "Email"
				),
				"phone_number": get_request_phone_number(args)
				if gateway_account.get("payment_channel") == "Phone"
				else args.get("phone_number") or None,
			}
		)

		if selected_payment_schedules:
			apply_payment_references(pr, payment_reference)

		# only a gateway charges the plans
		if subscription_plans and gateway_account.get("parent"):
			pr.is_a_subscription = 1
			pr.set(
				"subscription_plans",
				[
					{
						"plan": row.plan,
						"qty": row.qty,
					}
					for row in subscription_plans
				],
			)
		# Dimensions
		pr.update(
			{
				"cost_center": ref_doc.get("cost_center"),
				"project": ref_doc.get("project"),
			}
		)

		for dimension in get_accounting_dimensions():
			pr.update({dimension: ref_doc.get(dimension)})

		pr.flags.portal_payment = is_portal_payment

		if frappe.db.get_single_value("Accounts Settings", "create_pr_in_draft_status", cache=True):
			pr.insert(ignore_permissions=True)
		if args.submit_doc:
			if pr.get("__unsaved"):
				pr.insert(ignore_permissions=True)
			# portal payments are checked in get_portal_payment_args; desk users need their own submit permission
			pr.flags.ignore_permissions = is_portal_payment
			pr.submit()

		if ref_doc.doctype == "Sales Order" and not loyalty_points:
			clear_loyalty_points(ref_doc, pr)

	if args.order_type == "Shopping Cart":
		frappe.local.response["type"] = "redirect"
		frappe.local.response["location"] = pr.get_payment_url()

	if args.return_doc:
		return pr

	return pr.as_dict()


def get_payment_request_type(reference_doctype):
	# the document decides who pays, so a sale can't be requested as a payment to the customer
	return "Outward" if reference_doctype in ("Purchase Order", "Purchase Invoice") else "Inward"


def get_request_gateway_account(args, ref_doc, subscription_plans):
	# a gateway only collects money, and naming a bank account picks the bank route instead
	if args.payment_request_type == "Outward" or (
		args.get("bank_account") and not args.get("payment_gateway")
	):
		return frappe._dict()

	if args.get("payment_gateway") or args.get("payment_gateway_account"):
		return get_gateway_details(args) or frappe._dict()

	return (
		get_subscription_gateway_account(args.company, subscription_plans)
		or get_default_gateway_account(args.company, ref_doc.get("currency"), get_request_phone_number(args))
		or frappe._dict()
	)


def get_subscription_gateway_account(company, subscription_plans):
	# the plan's gateway is the one its subscription is billed through
	if not subscription_plans or not frappe.get_meta("Subscription Plan").has_field("payment_gateway"):
		return

	payment_gateway, payment_account = frappe.db.get_value(
		"Subscription Plan", subscription_plans[0].plan, ["payment_gateway", "payment_account"]
	)
	if payment_gateway:
		return get_gateway_details(
			frappe._dict(company=company, payment_gateway=payment_gateway, payment_account=payment_account)
		)


def get_request_bank_account(args, ref_doc, party_type, party, gateway_account):
	if args.payment_request_type == "Outward":
		return args.get("bank_account") or (get_party_bank_account(party_type, party) if party else "")

	# a gateway asks for payment through its link instead
	if args.get("bank_account") or gateway_account.get("parent"):
		return args.get("bank_account")

	return get_default_company_bank_account(ref_doc.company, party_type, party)


def get_request_phone_number(args) -> str | None:
	if args.get("phone_number"):
		return args.phone_number

	# older callers send the number as the recipient
	return args.get("recipient_id") if validate_phone_number(args.get("recipient_id")) else None


def get_portal_payment_args(
	doctype: str, docname: str, submit_doc: str | int | None, loyalty_points: str | int | None = None
) -> frappe._dict:
	"""Allow a portal user to pay only a submitted order or invoice of their own customer.

	Returns only the arguments the portal Pay button sends, so the rest comes from the document.
	"""
	from erpnext.controllers.website_list_for_contact import has_website_permission

	if doctype not in PORTAL_PAYABLE_DOCTYPES or not isinstance(docname, str):
		frappe.throw_permission_error()

	if not frappe.db.exists(doctype, docname):
		frappe.throw_permission_error()

	ref_doc = frappe.get_doc(doctype, docname)
	if ref_doc.docstatus != 1 or not has_website_permission(ref_doc, "read", frappe.session.user):
		frappe.throw_permission_error()

	return frappe._dict(
		dt=doctype,
		dn=docname,
		order_type="Shopping Cart",
		submit_doc=submit_doc,
		ref_doc=ref_doc,
		loyalty_points=cint(loyalty_points),
	)


def is_unbilled_shopping_cart_order(args: frappe._dict, ref_doc: Document) -> bool:
	"""Only a Sales Order with something left to bill can get an invoice once it is paid."""
	return (
		args.order_type == "Shopping Cart"
		and ref_doc.doctype == "Sales Order"
		and flt(ref_doc.get("per_billed")) < 100
	)


def apply_loyalty_points(sales_order, loyalty_points: int, ignore_permissions: bool = False) -> float:
	from erpnext.accounts.doctype.loyalty_program.loyalty_program import validate_loyalty_points

	if sales_order.order_type != "Shopping Cart":
		frappe.throw(_("Loyalty Points can be redeemed in a Payment Request only for Shopping Cart orders"))

	# a portal user has no write access; get_portal_payment_args has checked that the order is theirs
	if not ignore_permissions:
		sales_order.check_permission("write")
	loyalty_amount = validate_loyalty_points(sales_order, loyalty_points, ignore_permissions)
	if loyalty_amount is None:
		frappe.throw(_("Customer {0} is not enrolled in a Loyalty Program").format(sales_order.customer))

	validate_loyalty_points_used_in_other_orders(sales_order, loyalty_points)
	sales_order.db_update()
	return loyalty_amount


def clear_loyalty_points(sales_order, payment_request):
	if not (sales_order.loyalty_points or sales_order.loyalty_amount):
		return

	# a request that is not submitted can be discarded, so it must not drop the points of a submitted one
	if not payment_request.docstatus and frappe.db.exists(
		"Payment Request",
		{"reference_doctype": sales_order.doctype, "reference_name": sales_order.name, "docstatus": 1},
	):
		return

	sales_order.db_set({"loyalty_points": 0, "loyalty_amount": 0}, update_modified=False)


def validate_loyalty_points_used_in_other_orders(sales_order, loyalty_points: int):
	from erpnext.accounts.doctype.loyalty_program.loyalty_program import (
		get_redeemable_points,
		validate_points_not_held_by_orders,
	)

	loyalty_program = frappe.db.get_value("Customer", sales_order.customer, "loyalty_program")
	available_points = get_redeemable_points(
		sales_order.customer, loyalty_program, sales_order.company, nowdate()
	)
	validate_points_not_held_by_orders(sales_order, loyalty_points, available_points, {sales_order.name})


def apply_payment_references(pr, payment_reference):
	existing_refs = pr.get("payment_reference") or []

	existing_ids = {r.get("payment_schedule") for r in existing_refs if r.get("payment_schedule")}
	new_refs = [r for r in (payment_reference or []) if r.get("payment_schedule") not in existing_ids]
	pr.set("payment_reference", existing_refs + new_refs)
	pr.set("grand_total", sum(flt(r.get("amount")) for r in pr.get("payment_reference")))


def get_selected_payment_schedules(ref_doc, selected: list) -> list[dict]:
	"""Return the reference document's own schedule rows for the selected row names."""
	if not isinstance(selected, list):
		frappe.throw(_("Invalid parameter. 'schedules' should be a list"))

	schedules = {row.name: row for row in ref_doc.get("payment_schedule") or []}
	rows = {}
	for selected_row in selected:
		name = selected_row.get("name") if isinstance(selected_row, dict) else None
		if name not in schedules:
			frappe.throw(
				_("Payment Schedule {0} does not belong to {1} {2}").format(
					frappe.bold(name), _(ref_doc.doctype), frappe.bold(ref_doc.name)
				)
			)
		if flt(schedules[name].outstanding) <= 0:
			frappe.throw(
				_("Row #{0} of the Payment Schedule in {1} {2} is already paid").format(
					schedules[name].idx, _(ref_doc.doctype), frappe.bold(ref_doc.name)
				)
			)
		rows[name] = {
			**schedules[name].as_dict(),
			"payment_amount": schedules[name].outstanding,
			"currency": ref_doc.get("currency"),
		}

	return list(rows.values())


def validate_schedules_not_requested(ref_doc, payment_schedules: list[dict]):
	requested_in = {row.payment_schedule: row.parent for row in get_existing_payment_references(ref_doc.name)}
	duplicate_schedules = [
		f"Payment Term: {row.get('payment_term')}, "
		f"Due Date: {row.get('due_date')}, "
		f"Amount: {row.get('payment_amount')} "
		f"(already requested in PR {requested_in[row['name']]})"
		for row in payment_schedules
		if row["name"] in requested_in
	]
	if duplicate_schedules:
		frappe.throw(
			_("The following payment schedule(s) already exist:\n{0}").format("\n".join(duplicate_schedules))
		)


def set_payment_references(payment_schedules: list[dict]) -> list[dict]:
	return [
		{
			"payment_term": row.get("payment_term"),
			"payment_schedule": row.get("name"),
			"description": row.get("description"),
			"due_date": row.get("due_date"),
			"amount": row.get("payment_amount"),
			"currency": row.get("currency"),
		}
		for row in payment_schedules
	]


def get_existing_payment_entry(ref_docname: str) -> str | None:
	return frappe.db.exists("Payment Entry Reference", {"reference_name": ref_docname, "docstatus": ["<", 2]})


# a payment without a term lowers what is owed but not the schedule, so its terms can't be relied on
def is_paid_outside_schedule(ref_doc) -> bool:
	if not get_existing_payment_entry(ref_doc.name):
		return False

	# these are in the party account currency, the schedule is in the document's
	rate = 1
	if ref_doc.get("party_account_currency") and ref_doc.party_account_currency != ref_doc.currency:
		rate = flt(ref_doc.conversion_rate) or 1

	if ref_doc.meta.has_field("outstanding_amount"):
		unpaid = flt(ref_doc.outstanding_amount) / rate
	else:
		unpaid = flt(ref_doc.rounded_total or ref_doc.grand_total) - flt(ref_doc.advance_paid) / rate

	scheduled = sum(flt(term.outstanding) for term in ref_doc.payment_schedule)
	# each term is rounded on its own
	tolerance = len(ref_doc.payment_schedule) / 10 ** ref_doc.precision("grand_total")
	return abs(scheduled - unpaid) > tolerance


def get_amount(ref_doc, payment_account=None):
	"""get amount based on doctype"""
	grand_total = 0

	dt = ref_doc.doctype
	if dt in ["Sales Order", "Purchase Order"]:
		advance_amount = flt(ref_doc.advance_paid)
		if ref_doc.party_account_currency != ref_doc.currency:
			advance_amount = flt(flt(ref_doc.advance_paid) / ref_doc.conversion_rate)

		grand_total = (flt(ref_doc.rounded_total) or flt(ref_doc.grand_total)) - advance_amount

	elif dt in ["Sales Invoice", "Purchase Invoice"]:
		if (
			dt == "Sales Invoice"
			and ref_doc.is_pos
			and ref_doc.payments
			and any(
				[
					payment.type == "Phone" and payment.account == payment_account
					for payment in ref_doc.payments
				]
			)
		):
			grand_total = sum(
				[
					payment.amount
					for payment in ref_doc.payments
					if payment.type == "Phone" and payment.account == payment_account
				]
			)
		else:
			if ref_doc.party_account_currency == ref_doc.currency:
				grand_total = flt(ref_doc.outstanding_amount)
			else:
				grand_total = flt(flt(ref_doc.outstanding_amount) / ref_doc.conversion_rate)
	elif dt == "POS Invoice":
		for pay in ref_doc.payments:
			if pay.type == "Phone" and pay.account == payment_account:
				grand_total = pay.amount
				break
	elif dt == "Fees":
		grand_total = ref_doc.outstanding_amount

	return flt(grand_total, get_currency_precision()) if grand_total > 0 else 0


def get_irequest_status(payment_requests: None | list = None) -> list:
	IR = frappe.qb.DocType("Integration Request")
	res = []
	if payment_requests:
		res = (
			frappe.qb.from_(IR)
			.select(IR.name)
			.where(IR.reference_doctype.eq("Payment Request"))
			.where(IR.reference_docname.isin(payment_requests))
			.where(IR.status.isin(["Authorized", "Completed"]))
			.run(as_dict=True)
		)
	return res


def cancel_old_payment_requests(ref_dt, ref_dn, ignore_permissions=False):
	PR = frappe.qb.DocType("Payment Request")

	if res := (
		frappe.qb.from_(PR)
		.select(PR.name)
		.where(PR.reference_doctype == ref_dt)
		.where(PR.reference_name == ref_dn)
		.where(PR.docstatus == 1)
		.where(PR.status.isin(["Draft", "Requested"]))
		.run(as_dict=True)
	):
		if get_irequest_status([x.name for x in res]):
			frappe.throw(_("Another Payment Request is already processed"))
		else:
			for x in res:
				doc = frappe.get_doc("Payment Request", x.name)
				doc.flags.ignore_permissions = ignore_permissions
				doc.cancel()

				if ireqs := get_irequests_of_payment_request(doc.name):
					for ireq in ireqs:
						frappe.db.set_value("Integration Request", ireq.name, "status", "Cancelled")


def get_existing_payment_request_amount(ref_doc, statuses: list | None = None) -> float:
	"""
	Return the total amount of Payment Requests against a reference document.
	"""
	PR = frappe.qb.DocType("Payment Request")

	query = (
		frappe.qb.from_(PR)
		.select(Sum(PR.outstanding_amount))
		.where(PR.reference_doctype == ref_doc.doctype)
		.where(PR.reference_name == ref_doc.name)
		.where(PR.docstatus == 1)
	)

	if statuses:
		query = query.where(PR.status.isin(statuses))

	response = query.run()

	os_amount_in_transaction_currency = flt(response[0][0] if response[0] else 0)
	if ref_doc.doctype in ("Sales Order", "Purchase Order"):
		os_amount_in_transaction_currency += get_requested_amount_paid_on_invoices(ref_doc, statuses)

	if ref_doc.currency != ref_doc.party_account_currency:
		os_amount_in_transaction_currency = flt(os_amount_in_transaction_currency / ref_doc.conversion_rate)

	return os_amount_in_transaction_currency


# an order's advance_paid misses this, so it would be requested again;
# an advance moved to an invoice names the order on its row and is already in advance_paid
def get_requested_amount_paid_on_invoices(order, statuses: list | None = None) -> float:
	PR = frappe.qb.DocType("Payment Request")
	reference = frappe.qb.DocType("Payment Entry Reference")

	query = (
		frappe.qb.from_(reference)
		.join(PR)
		.on(PR.name == reference.payment_request)
		.select(Sum(reference.allocated_amount))
		.where(PR.reference_doctype == order.doctype)
		.where(PR.reference_name == order.name)
		.where(PR.docstatus == 1)
		.where(reference.docstatus == 1)
		.where(reference.reference_doctype != order.doctype)
		.where(reference.advance_voucher_no.isnull() | (reference.advance_voucher_no != order.name))
	)
	if statuses:
		query = query.where(PR.status.isin(statuses))

	return flt(query.run()[0][0])


def get_gateway_details(args):  # nosemgrep
	"""
	Return gateway and payment account of the named payment gateway
	"""
	if "payments" not in frappe.get_installed_apps():
		return

	if args.get("payment_gateway_account"):
		# migrated rows keep their old names, so callers of the old argument get the same row
		filters = {"parenttype": "Payment Gateway", "name": args.payment_gateway_account}
	else:
		filters = {"parenttype": "Payment Gateway", "company": args.company, "parent": args.payment_gateway}
		if args.get("payment_account"):
			filters["payment_account"] = args.payment_account

	return get_payment_gateway_account(filters)


def get_default_gateway_account(company, currency=None, phone_number=None):
	if "payments" not in frappe.get_installed_apps():
		return

	accounts = frappe.get_all(
		"Payment Gateway Account",
		filters={"parenttype": "Payment Gateway", "company": company},
		fields=["parent", "payment_account", "payment_channel", "message", "currency", "is_default"],
		order_by="is_default desc, creation asc",
	)
	# a phone gateway can only ask a number
	if accounts and accounts[0].is_default and (accounts[0].payment_channel != "Phone" or phone_number):
		return accounts[0]

	# nobody chose the others as the default, so one is only picked if it collects in the document's currency
	return next(
		(
			account
			for account in accounts
			if account.payment_channel != "Phone" and account.currency == currency
		),
		None,
	)


def get_payment_gateway_account(filter):
	return frappe.db.get_value(
		"Payment Gateway Account",
		filter,
		["parent", "payment_account", "payment_channel", "message"],
		as_dict=1,
		order_by="is_default desc, creation asc",
	)


@frappe.whitelist()
def make_payment_entry(docname: str):
	doc = frappe.get_doc("Payment Request", docname)
	doc.check_permission("read")
	return doc.create_payment_entry(submit=False).as_dict()


# a Payment Entry updates the schedule by the name of the term
def has_distinct_payment_terms(ref_doc) -> bool:
	terms = [row.payment_term for row in ref_doc.get("payment_schedule") or []]
	return bool(terms) and all(terms) and len(set(terms)) == len(terms)


def get_unpaid_terms(ref_doc, party_account_currency: str) -> list[frappe._dict]:
	terms = get_reference_as_per_payment_terms(
		ref_doc.payment_schedule, ref_doc.doctype, ref_doc.name, ref_doc, 0, 0, party_account_currency
	)
	return [frappe._dict(term) for term in terms]


# the requested terms are paid first, anything left goes to the other terms in order
def split_by_payment_terms(reference: dict, unpaid_terms: list, requested_terms: set) -> list[dict]:
	precision = frappe.get_precision("Payment Entry Reference", "allocated_amount")
	remaining = flt(reference["allocated_amount"], precision)
	references = []

	for term in sorted(unpaid_terms, key=lambda term: term.payment_term not in requested_terms):
		allocated_amount = min(flt(term.payment_term_outstanding, precision), remaining)
		if allocated_amount <= 0:
			continue

		references.append(
			{
				**reference,
				"payment_term": term.payment_term,
				"payment_term_outstanding": term.payment_term_outstanding,
				"allocated_amount": allocated_amount,
			}
		)
		# the next request on this document can only use what is left of the term
		term.payment_term_outstanding = flt(term.payment_term_outstanding - allocated_amount, precision)
		remaining = flt(remaining - allocated_amount, precision)

	return references


def is_fully_allocated(references: list[dict], amount: float) -> bool:
	precision = frappe.get_precision("Payment Entry Reference", "allocated_amount")
	return not flt(amount - sum(row["allocated_amount"] for row in references), precision)


def get_requested_amount_in_party_account_currency(doc) -> float:
	"""Return the total requested amount converted to party account currency when applicable."""
	company = doc.get("company")
	if (
		doc.get("currency") != doc.get("party_account_currency")
		and doc.get("party_account_currency") == get_company_currency(company)
		and doc.get("reference_doctype")
		and doc.get("reference_name")
	):
		invoice = frappe.get_value(
			doc.get("reference_doctype"),
			doc.get("reference_name"),
			["rounded_total", "grand_total", "base_rounded_total", "base_grand_total"],
			as_dict=1,
		)
		if invoice:
			grand_total = invoice.get("rounded_total") or invoice.get("grand_total")
			base_grand_total = invoice.get("base_rounded_total") or invoice.get("base_grand_total")
			if grand_total:
				precision = (
					doc.precision("outstanding_amount")
					if callable(getattr(doc, "precision", None))
					else frappe.get_precision(
						"Payment Request", "outstanding_amount", currency=doc.get("party_account_currency")
					)
				)
				return flt(
					flt(doc.get("grand_total")) / grand_total * base_grand_total,
					precision,
				)

	return flt(doc.get("grand_total"))


def update_payment_requests_as_per_pe_references(references=None, cancel=False):
	"""
	Update Payment Request's `Status` and `Outstanding Amount` based on Payment Entry Reference's `Allocated Amount`.
	"""
	if not references:
		return

	precision = frappe.get_precision("Payment Entry Reference", "allocated_amount")
	referenced_payment_requests = {
		pr.name: pr
		for pr in get_payment_requests_with_total_requested(
			list({row.payment_request for row in references if row.payment_request})
		)
	}
	doc_updates = {}
	orders_paid_through_invoices = set()

	for ref in references:
		if not ref.payment_request:
			continue

		payment_request = referenced_payment_requests[ref.payment_request]
		pr_outstanding = payment_request["outstanding_amount"]

		request_on = (payment_request.reference_doctype, payment_request.reference_name)
		if request_on != (ref.reference_doctype, ref.reference_name):
			orders_paid_through_invoices.add(request_on)

		# update outstanding amount
		new_outstanding_amount = flt(
			pr_outstanding + ref.allocated_amount if cancel else pr_outstanding - ref.allocated_amount,
			precision,
		)

		# to handle same payment request for the multiple allocations
		payment_request["outstanding_amount"] = new_outstanding_amount

		if not cancel and new_outstanding_amount < 0:
			frappe.throw(
				msg=_(
					"The allocated amount is greater than the outstanding amount of Payment Request {0}"
				).format(ref.payment_request),
				title=_("Invalid Allocated Amount"),
			)

		# prepare bulk update data
		doc_updates[ref.payment_request] = {
			"outstanding_amount": new_outstanding_amount,
			"status": get_payment_request_status(
				payment_request, new_outstanding_amount, payment_request.total_requested, precision
			),
		}

	# bulk update all payment requests
	if doc_updates:
		frappe.db.bulk_update("Payment Request", doc_updates)

	if doc_updates:
		from erpnext.accounts.doctype.payment_order.payment_order import update_payment_orders_of_requests

		update_payment_orders_of_requests(list(doc_updates))

	# the payment entry refreshes only the documents on its rows
	for doctype, name in orders_paid_through_invoices:
		if doctype in get_advance_payment_doctypes():
			frappe.get_doc(doctype, name).set_advance_payment_status()


def get_payment_requests_with_total_requested(names: list[str]) -> list[frappe._dict]:
	payment_requests = frappe.get_all(
		"Payment Request",
		filters={"name": ["in", names]},
		fields=[
			"name",
			"grand_total",
			"outstanding_amount",
			"payment_request_type",
			"currency",
			"party_account_currency",
			"company",
			"reference_doctype",
			"reference_name",
		],
	)
	for payment_request in payment_requests:
		payment_request.total_requested = get_requested_amount_in_party_account_currency(payment_request)

	return payment_requests


def get_payment_request_status(payment_request, outstanding_amount, total_requested, precision):
	if total_requested > 0 and flt(outstanding_amount, precision) >= flt(total_requested, precision):
		return "Initiated" if payment_request.payment_request_type == "Outward" else "Requested"

	return "Paid" if outstanding_amount <= 0 else "Partially Paid"


@frappe.whitelist()
def get_default_message(payment_gateway: str | None = None) -> str:
	"""Return the default email body, with the payment link for a gateway and the bank details otherwise."""
	greeting = """
		{% set contact = doc.contact_display or payment_request.party_name %}
		<p>{% if contact %}{{ _("Dear {0},").format(contact) | e }}{% else %}{{ _("Hello,") }}{% endif %}</p>
	"""
	gateway_body = """
		<p>{{ _("Please pay {0} for {1} {2} online using the link below.").format(
			payment_request.get_formatted("grand_total"), _(doc.doctype), doc.name
		) }}</p>
		<p><a class="btn btn-primary" href="{{ payment_url }}">{{ _("Make Payment") }}</a></p>
	"""
	bank_body = """
		<p>{{ _("Please transfer {0} for {1} {2} to the bank account below.").format(
			payment_request.get_formatted("grand_total"), _(doc.doctype), doc.name
		) }}</p>
		{{ bank_details }}
		<p>{{ _("Please quote {0} as the payment reference, so we can match your payment.").format(doc.name) }}</p>
	"""
	# a request for selected payment terms has due dates of its own
	closing = """
		{% if doc.due_date and not payment_request.payment_reference %}
		<p>{{ _("Due Date") }}: {{ doc.get_formatted("due_date") }}</p>
		{% endif %}
		<p>{{ _("If you have any questions, please get back to us.") }}</p>
		<p>{{ _("Thank you for your business!") }}</p>
	"""
	parts = (greeting, gateway_body if payment_gateway else bank_body, closing)
	return "\n".join(dedent(part).strip() for part in parts)


@frappe.whitelist()
def get_subscription_details(reference_doctype: str, reference_name: str) -> list[dict]:
	frappe.has_permission(reference_doctype, "read", reference_name, throw=True)
	return get_subscription_plans(reference_doctype, reference_name)


def get_subscription_plans(reference_doctype: str, reference_name: str) -> list[dict]:
	if not frappe.get_meta(reference_doctype).has_field("subscription"):
		return []

	subscription = frappe.db.get_value(reference_doctype, reference_name, "subscription")

	if not subscription:
		return []

	return frappe.get_all(
		"Subscription Plan Detail",
		filters={"parent": subscription, "parenttype": "Subscription", "parentfield": "plans"},
		fields=[
			"plan",
			"qty",
		],
	)


@frappe.whitelist()
def make_payment_order(source_name: str, target_doc: str | dict | Document | None = None):
	from frappe.model.mapper import get_mapped_doc

	def set_missing_values(source, target):
		target.payment_order_type = "Payment Request"
		target.company = target.company or source.company
		target.append(
			"references",
			{
				"reference_doctype": source.reference_doctype,
				"reference_name": source.reference_name,
				# the supplier is paid in the party account currency
				"amount": source.outstanding_amount,
				"supplier": source.party,
				"payment_request": source_name,
				"mode_of_payment": source.mode_of_payment,
				"bank_account": source.bank_account,
				"account": source.account,
			},
		)

	doclist = get_mapped_doc(
		"Payment Request",
		source_name,
		{
			"Payment Request": {
				"doctype": "Payment Order",
				# keep the company of an existing order; references are validated against it
				"field_no_map": ["status", "company"] if target_doc else ["status"],
			}
		},
		target_doc,
		set_missing_values,
	)

	return doclist


def validate_payment(doc, method=None):
	if doc.reference_doctype != "Payment Request" or (
		frappe.db.get_value(doc.reference_doctype, doc.reference_docname, "status") != "Paid"
	):
		return

	frappe.throw(
		_("The Payment Request {0} is already paid, cannot process payment twice").format(
			doc.reference_docname
		)
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_bank_account_query(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict
):
	filters = frappe._dict(filters or {})
	if not filters.company and not (filters.party_type and filters.party):
		return []

	bank_account = frappe.qb.DocType("Bank Account")
	ownership = bank_account.name == ""
	if filters.company:
		ownership = (bank_account.is_company_account == 1) & (bank_account.company == filters.company)
	if filters.party_type and filters.party:
		ownership |= (
			(bank_account.is_company_account == 0)
			& (bank_account.party_type == filters.party_type)
			& (bank_account.party == filters.party)
		)

	return (
		frappe.qb.get_query("Bank Account", fields=["name", "bank", "account"], ignore_permissions=False)
		.where(bank_account.disabled == 0)
		.where(ownership)
		.where(bank_account[searchfield].like(f"%{txt}%"))
		.orderby(bank_account.name)
		.limit(page_len)
		.offset(start)
		.run(as_list=True)
	)


@frappe.whitelist()
def get_open_payment_requests_query(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict
):
	# permission checks in `get_list()`
	filters = frappe._dict(filters)

	if not filters.reference_doctype or not filters.reference_name:
		return []

	if txt:
		filters.name = ["like", f"%{txt}%"]

	invoice = (filters.reference_doctype, filters.reference_name)
	# requests made on the orders an invoice was billed from can be picked for it too
	references = [invoice, *sorted(get_orders_of_invoices({invoice}).get(invoice, ()))]

	open_payment_requests = []
	for reference_doctype, reference_name in references:
		open_payment_requests += frappe.get_list(
			"Payment Request",
			filters={**filters, "reference_doctype": reference_doctype, "reference_name": reference_name},
			fields=[
				"name",
				"reference_doctype",
				"reference_name",
				"transaction_date",
				"creation",
				"grand_total",
				"outstanding_amount",
			],
		)

	open_payment_requests.sort(key=lambda pr: (pr.transaction_date or pr.creation.date(), pr.creation))

	# rows, not dicts: link search no longer passes dicts through
	return [
		(
			pr.name,
			_("Against: {0} {1}").format(_(pr.reference_doctype), pr.reference_name),
			_("Grand Total: {0}").format(pr.grand_total),
			_("Outstanding Amount: {0}").format(pr.outstanding_amount),
		)
		for pr in open_payment_requests
	]


def get_irequests_of_payment_request(doc: str | None = None) -> list:
	res = []
	if doc:
		res = frappe.db.get_all(
			"Integration Request",
			{
				"reference_doctype": "Payment Request",
				"reference_docname": doc,
				"status": "Queued",
			},
		)
	return res


@frappe.whitelist()
def get_available_payment_schedules(reference_doctype: str, reference_name: str):
	ref_doc = frappe.get_doc(reference_doctype, reference_name)
	ref_doc.check_permission()

	# a single row is the whole document, there is nothing to choose
	if len(ref_doc.get("payment_schedule") or []) < 2:
		return []

	if is_paid_outside_schedule(ref_doc):
		return []

	existing_refs = get_existing_payment_references(reference_name)
	existing_ids = {r["payment_schedule"] for r in existing_refs if r.get("payment_schedule")}

	return [
		{**r.as_dict(), "payment_amount": r.outstanding}
		for r in ref_doc.payment_schedule
		if r.name not in existing_ids and flt(r.outstanding) > 0
	]


def get_existing_payment_references(reference_name):
	PR = frappe.qb.DocType("Payment Request")
	PRF = frappe.qb.DocType("Payment Reference")

	result = (
		frappe.qb.from_(PR)
		.join(PRF)
		.on(PR.name == PRF.parent)
		.select(PRF.payment_schedule, PRF.parent)
		.where(PR.reference_name == reference_name)
		.where(PR.docstatus < 2)
		.where(
			PR.status.isin(["Draft", "Requested", "Initiated", "Partially Paid", "Payment Ordered", "Paid"])
		)
	).run(as_dict=True)

	return result


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_payment_account(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	frappe.has_permission("Payment Gateway", "read", throw=True)

	filters = frappe._dict(filters or {})
	if not filters.payment_gateway:
		return []

	account = frappe.qb.DocType("Payment Gateway Account")
	query = (
		frappe.qb.from_(account)
		.select(account.payment_account)
		.where(account.parent == filters.payment_gateway)
		.where(account.parenttype == "Payment Gateway")
		.where(account.payment_account.like(f"%{txt}%"))
		.limit(page_len)
		.offset(start)
	)
	if filters.company:
		query = query.where(account.company == filters.company)

	return query.run()
