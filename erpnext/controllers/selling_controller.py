# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from collections import defaultdict

import frappe
from frappe import _, bold, throw
from frappe.query_builder import Order
from frappe.query_builder.functions import Min, Sum
from frappe.utils import cint, escape_html, flt, get_link_to_form, getdate, nowtime, to_timedelta

import erpnext
from erpnext.accounts.default_accounts import INCOME, get_default_account
from erpnext.accounts.party import render_address
from erpnext.accounts.services.taxes import _get_taxes_and_charges
from erpnext.controllers.sales_and_purchase_return import get_rate_for_return, is_batch_expired
from erpnext.controllers.stock_controller import StockController
from erpnext.selling.doctype.customer.customer import is_customer_blocked
from erpnext.setup.doctype.terms_and_conditions.terms_and_conditions import validate_terms_and_conditions
from erpnext.stock.doctype.item.item import set_item_default, validate_item_uoms
from erpnext.stock.doctype.packed_item.packed_item import get_bundle_version_for_row
from erpnext.stock.get_item_details import _get_bin_details, get_conversion_factor
from erpnext.stock.stock_ledger import throw_valuation_rate_missing
from erpnext.stock.utils import _get_incoming_rate, get_combine_datetime, get_valuation_method


class SellingController(StockController):
	def __setup__(self):
		self.flags.ignore_permlevel_for_fields = ["selling_price_list", "price_list_currency"]

	def onload(self):
		super().onload()
		if (
			self.doctype in ("Sales Order", "Delivery Note", "Sales Invoice", "Quotation")
			and self.docstatus.is_draft()
			and not hasattr(self, "_action")
		):
			for item in self.get("items") + (self.get("packed_items") or []):
				company = self.company

				item.update(
					_get_bin_details(
						item.item_code, item.warehouse, company=company, include_child_warehouses=True
					)
				)

		if self.docstatus == 1 and self.doctype in ["Delivery Note", "Sales Invoice"]:
			self.set_onload(
				"allow_to_make_qc_after_submission",
				frappe.get_single_value(
					"Stock Settings", "allow_to_make_quality_inspection_after_purchase_or_delivery"
				),
			)

		if self.docstatus.is_draft() and self.get("company") and not self.get("terms"):
			if not self.get("tc_name"):
				self.tc_name = frappe.get_value("Company", self.company, "default_selling_terms")
			tnc = frappe.get_cached_doc("Terms and Conditions", self.tc_name) if self.tc_name else None
			if tnc and not tnc.disabled and tnc.get("selling"):
				self.set_missing_terms_for_display()

	def validate(self):
		validate_terms_and_conditions(self.get("tc_name"), "selling")
		super().validate()
		self.ensure_customer_is_not_blocked()
		self.validate_items()
		validate_item_uoms(self.get("items"))
		if not (self.get("is_debit_note") or self.get("is_return")):
			self.validate_max_discount()
		self.validate_selling_price()
		self.set_qty_as_per_stock_uom()
		self.set_po_nos(for_validate=True)
		self.set_gross_profit()
		set_default_income_account_for_item(self)
		self.set_customer_address()
		self.validate_price_list_country()
		self.validate_for_duplicate_items()
		self.validate_target_warehouse()
		if self.doctype == "Sales Invoice":
			self.validate_against_stock_reservation_entries()
		self.validate_auto_repeat_subscription_dates()
		self.validate_sample_retention_warehouse()
		for table_field in ["items", "packed_items"]:
			if self.get(table_field):
				self.set_serial_and_batch_bundle(table_field)

	def before_update_after_submit(self):
		if self.meta.get_field("sales_team") and self.is_child_table_same("sales_team"):
			return

		self.calculate_commission()
		self.calculate_contribution()

	def validate_against_stock_reservation_entries(self):
		if self.get("is_return") or (self.doctype == "Sales Invoice" and not cint(self.get("update_stock"))):
			return

		so_field = "against_sales_order" if self.doctype == "Delivery Note" else "sales_order"
		rows = [item for item in self.get("items") if item.get(so_field) and item.so_detail]
		reserved_warehouses = get_reserved_warehouses_by_order_row([item.so_detail for item in rows])
		for item in rows:
			warehouses = reserved_warehouses.get(item.so_detail)
			if not warehouses:
				continue

			if not item.warehouse:
				item.warehouse = warehouses[0]
			elif item.warehouse not in warehouses:
				frappe.throw(
					_("Row #{0}: Stock is reserved for item {1} in warehouse {2}.").format(
						item.idx,
						frappe.bold(item.item_code),
						frappe.bold(warehouses[0])
						if len(warehouses) == 1
						else _("{0} and {1}").format(
							frappe.bold(", ".join(warehouses[:-1])), frappe.bold(warehouses[-1])
						),
					),
					title=_("Stock Reservation Warehouse Mismatch"),
				)

	def validate_price_list_country(self):
		from erpnext.stock.doctype.price_list.price_list import validate_price_list_country

		if self.get("is_return") or not self.get("customer_address"):
			return

		country = frappe.db.get_value("Address", self.customer_address, "country")
		validate_price_list_country(self.get("selling_price_list"), country)

	def validate_standalone_serial_nos_customer(self):
		if not self.is_return or self.return_against:
			return

		if self.doctype in ["Sales Invoice", "Delivery Note"]:
			bundle_ids = [d.serial_and_batch_bundle for d in self.get("items") if d.serial_and_batch_bundle]
			if not bundle_ids:
				return

			serial_nos = frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": ("in", bundle_ids), "serial_no": ("is", "set")},
				pluck="serial_no",
			)

			if not serial_nos:
				return

			if serial_nos := frappe.get_all(
				"Serial No",
				filters={"name": ("in", serial_nos), "customer": ("is", "set")},
				fields=["serial_no", "customer"],
			):
				for sn in serial_nos:
					if sn.customer and sn.customer != self.customer:
						frappe.throw(
							_(
								"Serial No {0} is already assigned to customer {1}. Can only be returned against the customer {1}"
							).format(frappe.bold(escape_html(sn.serial_no)), frappe.bold(sn.customer)),
							title=_("Serial No Already Assigned"),
						)

	def set_missing_values(self, for_validate=False):
		super().set_missing_values(for_validate)

		# set contact and address details for customer, if they are not mentioned
		self.set_missing_lead_customer_details(for_validate=for_validate)
		self.set_price_list_and_item_details(for_validate=for_validate)
		self.set_company_contact_person()

	def set_missing_lead_customer_details(self, for_validate=False):
		customer, lead = None, None
		if getattr(self, "customer", None):
			customer = self.customer
		elif self.doctype == "Opportunity" and self.party_name:
			if self.opportunity_from == "Customer":
				customer = self.party_name
			else:
				lead = self.party_name
		elif self.doctype == "Quotation" and self.party_name:
			if self.quotation_to == "Customer":
				customer = self.party_name
			elif self.quotation_to == "Lead":
				lead = self.party_name

		if customer:
			from erpnext.accounts.party import _get_party_details

			party_details = _get_party_details(
				customer,
				ignore_permissions=self.flags.ignore_permissions,
				doctype=self.doctype,
				company=self.company,
				posting_date=self.get("posting_date") or self.get("transaction_date"),
				fetch_payment_terms_template=self.has_value_changed("company"),
				party_address=self.customer_address,
				shipping_address=self.shipping_address_name,
				company_address=self.get("company_address"),
				contact_person=self.get("contact_person"),
			)
			if not self.meta.get_field("sales_team"):
				party_details.pop("sales_team")
			if self.get("sales_partner"):
				party_details.pop("commission_rate", None)
			self.update_if_missing(party_details)
			self.set_contact_details()

		elif lead:
			from erpnext.crm.doctype.lead.lead import get_lead_details

			self.update_if_missing(
				get_lead_details(
					lead,
					posting_date=self.get("transaction_date") or self.get("posting_date"),
					company=self.company,
					doctype=self.doctype,
				)
			)

		if self.get("taxes_and_charges") and not self.get("taxes") and not for_validate:
			taxes = _get_taxes_and_charges("Sales Taxes and Charges Template", self.taxes_and_charges)
			for tax in taxes:
				self.append("taxes", tax)

	def set_price_list_and_item_details(self, for_validate=False):
		self.set_price_list_currency("Selling")
		self.set_missing_item_details(for_validate=for_validate)

	def set_company_contact_person(self):
		"""Set the Company's Default Sales Contact as Company Contact Person."""
		if self.company and self.meta.has_field("company_contact_person") and not self.company_contact_person:
			self.company_contact_person = frappe.get_cached_value(
				"Company", self.company, "default_sales_contact"
			)

	def set_total_in_words(self):
		from frappe.utils import money_in_words

		if self.meta.get_field("base_in_words"):
			base_amount = abs(
				flt(self.base_grand_total if self.is_rounded_total_disabled() else self.base_rounded_total)
			)
			self.base_in_words = money_in_words(base_amount, self.company_currency)

		if self.meta.get_field("in_words"):
			amount = abs(flt(self.grand_total if self.is_rounded_total_disabled() else self.rounded_total))
			self.in_words = money_in_words(amount, self.currency)

	def calculate_commission(self):
		if not self.meta.get_field("commission_rate"):
			return

		if not self.get("sales_partner"):
			self.commission_rate = 0
		elif self.commission_rate is None or (
			self.get_doc_before_save()
			and self.has_value_changed("sales_partner")
			and not self.has_value_changed("commission_rate")
		):
			self.commission_rate = (
				frappe.get_cached_value("Sales Partner", self.sales_partner, "commission_rate") or 0
			)

		self.round_floats_in(self, ("amount_eligible_for_commission", "commission_rate"))

		if not (0 <= self.commission_rate <= 100.0):
			throw(
				"{} {}".format(
					self.meta.get_translated_label("commission_rate"),
					_("must be between 0 and 100"),
				)
			)

		self.amount_eligible_for_commission = sum(
			item.base_net_amount for item in self.items if item.grant_commission
		)

		self.total_commission = flt(
			self.amount_eligible_for_commission * self.commission_rate / 100.0,
			self.precision("total_commission"),
		)

	def calculate_contribution(self):
		if not self.meta.get_field("sales_team"):
			return

		total = 0.0
		sales_team = self.get("sales_team")

		self.validate_sales_team(sales_team)

		for sales_person in sales_team:
			self.round_floats_in(sales_person)

			sales_person.allocated_amount = flt(
				flt(self.amount_eligible_for_commission) * sales_person.allocated_percentage / 100.0,
				self.precision("allocated_amount", sales_person),
			)

			sales_person.incentives = flt(
				sales_person.allocated_amount * flt(sales_person.commission_rate) / 100.0,
				self.precision("incentives", sales_person),
			)

			total += sales_person.allocated_percentage

		if sales_team and flt(total, self.precision("allocated_percentage", "sales_team")) != 100.0:
			throw(_("Total allocated percentage for sales team should be 100"))

	def validate_sales_team(self, sales_team):
		# Rows without a Sales Person are left to the mandatory check, which runs after validate.
		sales_team = [row for row in sales_team if row.sales_person]
		sales_persons = [d.sales_person for d in sales_team]

		if not sales_persons:
			return

		sales_person_status = frappe.db.get_all(
			"Sales Person",
			filters={"name": ["in", sales_persons]},
			fields=["name", "enabled", "commission_rate"],
		)

		inherited = set()
		if any(not row.enabled for row in sales_person_status):
			# rows carried over from a source document are historical references,
			# but a sales person newly assigned here is still a new assignment
			inherited = self.get_inherited_sales_persons()

		for row in sales_person_status:
			if not row.enabled and row.name not in inherited:
				frappe.throw(_("Sales Person <b>{0}</b> is disabled.").format(row.name))

		seen = set()
		for row in sales_team:
			if row.sales_person in seen:
				frappe.throw(
					_("Sales Person {0} is repeated in the sales team.").format(frappe.bold(row.sales_person))
				)
			seen.add(row.sales_person)
			if not 0 <= flt(row.allocated_percentage) <= 100:
				frappe.throw(_("Row #{0}: Contribution (%) must be between 0 and 100").format(row.idx))

		previous = self.get_doc_before_save()
		previous_rows = {row.name: row for row in previous.get("sales_team")} if previous else {}
		master_rates = {row.name: flt(row.commission_rate) for row in sales_person_status}
		return_rates = {}
		if self.get("is_return") and self.get("return_against"):
			source = frappe.get_doc(self.doctype, self.return_against)
			return_rates = {row.sales_person: row.commission_rate for row in source.sales_team}
		for row in sales_team:
			previous_row = previous_rows.get(row.name)
			if previous_row and previous_row.sales_person == row.sales_person:
				commission_rate = previous_row.commission_rate
			else:
				commission_rate = return_rates.get(row.sales_person, master_rates[row.sales_person])

			if any(not 0 <= flt(rate) <= 100 for rate in (row.commission_rate, commission_rate)):
				frappe.throw(_("Row #{0}: Commission Rate must be between 0 and 100").format(row.idx))
			row.commission_rate = commission_rate

	def get_inherited_sales_persons(self):
		"""Return the sales persons already on the documents this one inherits its sales team from."""
		inherited = set()

		for doctype, names in self.get_sales_team_sources().items():
			inherited.update(
				frappe.get_all(
					"Sales Team",
					filters={"parenttype": doctype, "parent": ["in", list(names)]},
					pluck="sales_person",
				)
			)

		return inherited

	def get_sales_team_sources(self):
		"""Return the documents whose sales team may be carried over here, grouped by doctype."""
		sources = {}

		def add(doctype, name):
			if name:
				sources.setdefault(doctype, set()).add(name)

		if self.get("is_return") or self.get("is_debit_note"):
			add(self.doctype, self.get("return_against"))
		add(self.doctype, self.get("amended_from"))

		# goods are already out, so billing them must not be blocked. every earlier step
		# in the flow can still be corrected, and is left to the enabled check
		if self.doctype == "Sales Invoice":
			for item in self.get("items") or []:
				add("Delivery Note", item.get("delivery_note"))

		return sources

	def validate_max_discount(self):
		for d in self.get("items"):
			if d.item_code:
				discount = flt(frappe.get_cached_value("Item", d.item_code, "max_discount"))

				if discount and (
					flt(d.discount_percentage) > discount
					or (
						flt(d.rate_with_margin) > 0
						and flt(d.discount_amount)
						> flt(flt(d.rate_with_margin) * discount / 100, d.precision("discount_amount"))
					)
				):
					frappe.throw(_("Maximum discount for Item {0} is {1}%").format(d.item_code, discount))

	def set_qty_as_per_stock_uom(self):
		allow_to_edit_stock_qty = frappe.get_single_value(
			"Stock Settings", "allow_to_edit_stock_uom_qty_for_sales"
		)

		for d in self.get("items"):
			if d.meta.get_field("stock_qty"):
				if not d.conversion_factor:
					frappe.throw(_("Row {0}: Conversion Factor is mandatory").format(d.idx))
				d.stock_qty = flt(d.qty) * flt(d.conversion_factor)
				if allow_to_edit_stock_qty:
					d.stock_qty = flt(d.stock_qty, d.precision("stock_qty"))

	def validate_selling_price(self):
		def throw_message(idx, item_name, rate, ref_rate_field):
			throw(
				_(
					"""Row #{0}: Selling rate for item {1} is lower than its {2}.
					Selling {3} should be at least {4}.<br><br>Alternatively,
					you can disable '{5}' in {6} to bypass
					this validation."""
				).format(
					idx,
					bold(item_name),
					bold(ref_rate_field),
					bold("net rate"),
					bold(rate),
					bold(frappe.get_meta("Selling Settings").get_translated_label("validate_selling_price")),
					get_link_to_form("Selling Settings"),
				),
				title=_("Invalid Selling Price"),
			)

		# a debit note's rate is an extra charge on an earlier sale, not a selling price
		if (
			self.get("is_return")
			or self.get("is_debit_note")
			or not frappe.get_single_value("Selling Settings", "validate_selling_price")
		):
			return

		# an internal transfer is not a sale, so neither rate applies
		if self.is_internal_transfer():
			return

		is_internal_customer = self.get("is_internal_customer")
		# bundle rows priced from their components get their final rate only once packed
		check_bundles = not frappe.get_single_value("Selling Settings", "editable_bundle_item_rates")

		for item in self.items:
			if not item.item_code or item.is_free_item:
				continue

			last_purchase_rate, is_stock_item = frappe.get_cached_value(
				"Item", item.item_code, ("last_purchase_rate", "is_stock_item")
			)

			last_purchase_rate_in_sales_uom = flt(
				last_purchase_rate * (item.conversion_factor or 1), item.precision("base_net_rate")
			)

			if flt(item.base_net_rate) < flt(last_purchase_rate_in_sales_uom):
				throw_message(item.idx, item.item_name, last_purchase_rate_in_sales_uom, "last purchase rate")

			# a bundle row is valued from the version it is packed from, so match that one
			is_bundle = check_bundles and not is_stock_item and get_bundle_version_for_row(item, self)
			if is_internal_customer or not (is_stock_item or is_bundle):
				continue

			rate_field = "valuation_rate" if self.doctype in ["Sales Order", "Quotation"] else "incoming_rate"
			if item.get(rate_field) and item.base_net_rate < (
				valuation_rate := flt(
					item.get(rate_field) * (item.conversion_factor or 1), item.precision("base_net_rate")
				)
			):
				throw_message(
					item.idx,
					item.item_name,
					valuation_rate,
					"valuation rate",
				)

	def make_packed_item_bundles(self):
		"""Make the missing bundles of packed rows. Only from submit on, once their qty is final."""
		from erpnext.stock.services.serial_batch_bundle_service import SerialBatchBundleService
		from erpnext.stock.services.serial_batch_validation_service import SerialBatchValidationService

		service = SerialBatchBundleService(self)
		packed_rows = [p for p in service.get_current_packed_rows() if not p.serial_and_batch_bundle]
		if not packed_rows:
			return

		picked_serial_nos = service.get_serial_nos_used_in_rows()
		picked_batches = service.get_batches_used_in_rows()
		item_rows = {d.name: d for d in self.items}
		for p in packed_rows:
			get_serial_and_batch_bundle(
				p, self, item_rows[p.parent_detail_docname], picked_serial_nos, picked_batches
			)

		# validate ran before these bundles existed
		validation = SerialBatchValidationService(self)
		if validation.is_batch_check_needed():
			validation.validate_outward_bundle_batches(rows=packed_rows)

	def get_item_list(self):
		il = []
		for d in self.get("items"):
			if self.has_product_bundle(d.item_code):
				for p in self.get("packed_items"):
					if p.parent_detail_docname == d.name and p.parent_item == d.item_code:
						# the packing details table's qty is already multiplied with parent's qty
						il.append(
							frappe._dict(
								{
									"warehouse": p.warehouse or d.warehouse,
									"item_code": p.item_code,
									"qty": flt(p.qty),
									"serial_no": p.serial_no if self.docstatus == 2 else None,
									"batch_no": p.batch_no if self.docstatus == 2 else None,
									"uom": p.uom,
									"serial_and_batch_bundle": p.serial_and_batch_bundle,
									"name": d.name,
									"project": d.get("project"),
									"target_warehouse": p.target_warehouse,
									"company": self.company,
									"voucher_type": self.doctype,
									"allow_zero_valuation": d.allow_zero_valuation_rate,
									"sales_invoice_item": d.get("sales_invoice_item"),
									"dn_detail": d.get("dn_detail"),
									"incoming_rate": p.get("incoming_rate"),
									"item_row": p,
								}
							)
						)
			else:
				il.append(
					frappe._dict(
						{
							"warehouse": d.warehouse,
							"item_code": d.item_code,
							"qty": d.stock_qty,
							"serial_no": d.serial_no if self.docstatus == 2 else None,
							"batch_no": d.batch_no if self.docstatus == 2 else None,
							"uom": d.uom,
							"stock_uom": d.stock_uom,
							"conversion_factor": d.conversion_factor,
							"serial_and_batch_bundle": d.serial_and_batch_bundle,
							"name": d.name,
							"project": d.get("project"),
							"target_warehouse": d.target_warehouse,
							"company": self.company,
							"voucher_type": self.doctype,
							"allow_zero_valuation": d.allow_zero_valuation_rate,
							"sales_invoice_item": d.get("sales_invoice_item"),
							"dn_detail": d.get("dn_detail"),
							"incoming_rate": d.get("incoming_rate"),
							"item_row": d,
						}
					)
				)

		return il

	def has_product_bundle(self, item_code):
		product_bundle_items = getattr(self, "_product_bundle_items", None)
		if product_bundle_items is None:
			self._product_bundle_items = product_bundle_items = {}

		if item_code not in product_bundle_items:
			self._fetch_product_bundle_items(item_code)

		return product_bundle_items[item_code]

	def _fetch_product_bundle_items(self, item_code):
		product_bundle_items = self._product_bundle_items
		items_to_fetch = {row.item_code for row in self.items if row.item_code not in product_bundle_items}
		# fetch for requisite item_code even if it is not in items
		items_to_fetch.add(item_code)

		items_with_product_bundle = {
			row.new_item_code
			for row in frappe.get_all(
				"Product Bundle",
				filters={
					"new_item_code": ("in", items_to_fetch),
					"is_active": 1,
					"docstatus": 1,
					"disabled": 0,
				},
				fields="new_item_code",
			)
		}

		for item_code in items_to_fetch:
			product_bundle_items[item_code] = item_code in items_with_product_bundle

	def get_already_delivered_qty(self, current_docname, so, so_detail):
		dn_item = frappe.qb.DocType("Delivery Note Item")
		delivered_via_dn = (
			frappe.qb.from_(dn_item)
			.select(Sum(dn_item.qty))
			.where(
				(dn_item.so_detail == so_detail)
				& (dn_item.docstatus == 1)
				& (dn_item.against_sales_order == so)
				& (dn_item.parent != current_docname)
			)
			.run()
		)

		si = frappe.qb.DocType("Sales Invoice")
		si_item = frappe.qb.DocType("Sales Invoice Item")
		delivered_via_si = (
			frappe.qb.from_(si_item)
			.inner_join(si)
			.on(si_item.parent == si.name)
			.select(Sum(si_item.qty))
			.where(
				(si.update_stock == 1)
				& (si_item.so_detail == so_detail)
				& (si.docstatus == 1)
				& (si_item.sales_order == so)
				& (si.name != current_docname)
			)
			.run()
		)

		total_delivered_qty = (flt(delivered_via_dn[0][0]) if delivered_via_dn else 0) + (
			flt(delivered_via_si[0][0]) if delivered_via_si else 0
		)

		return total_delivered_qty

	def get_so_qty_and_warehouse(self, so_detail):
		so_item = frappe.db.get_value(
			"Sales Order Item", {"name": so_detail, "docstatus": 1}, ["qty", "warehouse"], as_dict=True
		)
		so_qty = flt(so_item.qty) if so_item else 0.0
		so_warehouse = (so_item.warehouse if so_item else "") or ""
		return so_qty, so_warehouse

	def ensure_customer_is_not_blocked(self):
		# Consolidated POS invoices only merge POS invoices that already passed this check
		if self.doctype == "Quotation" or self.flags.is_consolidated or self.get("is_return"):
			return

		if self.customer and is_customer_blocked(self.customer):
			frappe.throw(_("{0} is blocked so this transaction cannot proceed").format(self.customer))

	def check_sales_order_on_hold_or_close(self, ref_fieldname):
		if self.is_return:
			return
		self.check_for_on_hold_or_closed_status("Sales Order", ref_fieldname)

	def update_reserved_qty(self):
		so_map = {}
		for d in self.get("items"):
			if d.so_detail:
				if self.doctype == "Delivery Note" and d.against_sales_order:
					so_map.setdefault(d.against_sales_order, []).append(d.so_detail)
				elif self.doctype == "Sales Invoice" and d.sales_order and self.update_stock:
					so_map.setdefault(d.sales_order, []).append(d.so_detail)

		for so, so_item_rows in so_map.items():
			if so and so_item_rows:
				sales_order = frappe.get_lazy_doc("Sales Order", so)

				if (sales_order.status == "Closed" and not self.is_return) or sales_order.status in [
					"Cancelled"
				]:
					frappe.throw(
						_("{0} {1} is cancelled or closed").format(_("Sales Order"), so),
						frappe.InvalidStatusError,
					)

				sales_order.update_reserved_qty(so_item_rows)

	def is_same_stand_alone_return(self, old_doc):
		"""The saved draft was a stand-alone return at the same posting date and time."""
		if not old_doc.get("is_return") or old_doc.get("return_against"):
			return False

		if getdate(old_doc.posting_date) != getdate(self.posting_date):
			return False

		# without Edit Posting Date and Time, the time moves to now on each save
		return not self.get("set_posting_time") or get_posting_time(old_doc) == get_posting_time(self)

	def get_previous_entries_for_rate(self, items):
		from erpnext.stock.bin_state import get_previous_entries_for_rate

		posting_datetime = get_combine_datetime(
			self.get("posting_date") or self.get("transaction_date"), self.get("posting_time") or nowtime()
		)
		item_warehouses = {(d.item_code, d.warehouse) for d in items if d.item_code and d.warehouse}
		return get_previous_entries_for_rate(item_warehouses, posting_datetime, self.company)

	def set_incoming_rate(self):
		def reset_incoming_rate():
			old_item = next(
				(
					item
					for item in (old_doc.get("items") + (old_doc.get("packed_items") or []))
					if item.name == d.name
				),
				None,
			)
			if not old_item:
				return

			# a stand-alone return keeps a rate the user entered
			precision = d.precision("incoming_rate")
			if is_standalone and flt(d.incoming_rate, precision) != flt(old_item.incoming_rate, precision):
				d.incoming_rate = flt(d.incoming_rate, precision)
				return

			old_qty = flt(old_item.get("stock_qty") or old_item.get("actual_qty") or old_item.get("qty"))
			# a stand-alone return comes in at the valuation rate, whatever its qty;
			# a bundle edited in place shows its new batches or serial nos only in the qty
			ignore_qty_change = (
				is_standalone and self.is_same_stand_alone_return(old_doc) and not d.serial_and_batch_bundle
			)
			if (
				old_item.item_code != d.item_code
				or old_item.warehouse != d.warehouse
				or (old_qty != qty and not ignore_qty_change)
				or old_item.serial_no != d.serial_no
				or get_serial_nos(old_item.serial_and_batch_bundle)
				!= get_serial_nos(d.serial_and_batch_bundle)
				or old_item.batch_no != d.batch_no
				or get_batch_nos(old_item.serial_and_batch_bundle) != get_batch_nos(d.serial_and_batch_bundle)
			):
				d.incoming_rate = 0

		is_standalone = self.get("is_return") and not self.get("return_against")

		if self.doctype not in ("Delivery Note", "Sales Invoice") and not (
			self.doctype == "POS Invoice" and is_standalone
		):
			return

		if (
			self.doctype in ("Sales Invoice", "POS Invoice")
			and not self.update_stock
			and not self.is_internal_transfer()
		):
			return

		from erpnext.stock.serial_batch_bundle import get_batch_nos, get_serial_nos

		allow_at_arms_length_price = frappe.get_cached_value(
			"Stock Settings", None, "allow_internal_transfer_at_arms_length_price"
		)
		set_zero_rate_for_expired_batch = frappe.db.get_single_value(
			"Selling Settings", "set_zero_rate_for_expired_batch"
		)

		old_doc = self.get_doc_before_save()
		items = self.get("items") + (self.get("packed_items") or [])
		previous_entries = self.get_previous_entries_for_rate(items)
		for d in items:
			if not frappe.get_cached_value("Item", d.item_code, "is_stock_item"):
				continue

			item_details = frappe.get_cached_value(
				"Item", d.item_code, ["has_serial_no", "has_batch_no", "has_expiry_date"], as_dict=1
			)

			if (
				set_zero_rate_for_expired_batch
				and item_details.has_batch_no
				and item_details.has_expiry_date
				and self.get("is_return")
				and not self.get("return_against")
				and is_batch_expired(d.batch_no, self.get("posting_date"))
			):
				# set incoming rate as zero for stand-lone credit note with expired batch
				d.incoming_rate = 0

			elif is_standalone and d.get("allow_zero_valuation_rate") and not d.incoming_rate:
				# stand-alone credit note received at zero value on purpose
				d.incoming_rate = 0

			elif not self.get("return_against") or (
				get_valuation_method(d.item_code, self.company) == "Moving Average"
				and self.get("is_return")
				and not item_details.has_serial_no
				and not item_details.has_batch_no
			):
				# Get incoming rate based on original item cost based on valuation method
				if d.doctype == "Packed Item":
					qty = flt(d.qty)
				else:
					qty = flt(d.get("stock_qty") or d.get("actual_qty") or d.get("qty"))

				if old_doc:
					reset_incoming_rate()

				if (
					not d.incoming_rate
					or ((self.is_new() or self.docstatus == 1) and not is_standalone)
					or self.is_internal_transfer()
					or (
						get_valuation_method(d.item_code, self.company) == "Moving Average"
						and self.get("is_return")
						and not is_standalone
					)
				):
					d.incoming_rate = _get_incoming_rate(
						{
							"item_code": d.item_code,
							"warehouse": d.warehouse,
							"posting_date": self.get("posting_date") or self.get("transaction_date"),
							"posting_time": self.get("posting_time") or nowtime(),
							"qty": qty if cint(self.get("is_return")) else (-1 * qty),
							"serial_and_batch_bundle": d.serial_and_batch_bundle,
							"company": self.company,
							"voucher_type": self.doctype,
							"voucher_no": self.name,
							"voucher_detail_no": d.name,
							"allow_zero_valuation": d.get("allow_zero_valuation_rate"),
							"batch_no": d.batch_no,
							"serial_no": d.serial_no,
						},
						raise_error_if_no_rate=is_standalone,
						fallbacks=not is_standalone,
						# an external stand-alone return has no sale to take its cost from
						use_valuation_rate=is_standalone and not self.is_internal_transfer(),
						previous_sle=previous_entries.get((d.item_code, d.warehouse)),
					)

				if (
					not d.incoming_rate
					and self.get("return_against")
					and self.get("is_return")
					and get_valuation_method(d.item_code, self.company) == "Moving Average"
				):
					d.incoming_rate = get_rate_for_return(
						self.doctype, self.name, d.item_code, self.return_against, item_row=d
					)

				if (
					is_standalone
					and not d.incoming_rate
					and not self.is_internal_transfer()
					and not d.get("allow_zero_valuation_rate")
					and erpnext.is_perpetual_inventory_enabled(self.company)
				):
					# a batch or serial no with no stock history in the warehouse has no cost to return at
					throw_valuation_rate_missing(d.item_code, self.doctype, self.name, fallbacks=False)

				# For internal transfers use incoming rate as the valuation rate
				if self.is_internal_transfer():
					if self.doctype == "Delivery Note" or self.get("update_stock"):
						if d.doctype != "Packed Item":
							if allow_at_arms_length_price:
								continue

							rate = flt(flt(d.incoming_rate) * flt(d.conversion_factor or 1.0))

							if flt(d.rate, d.precision("incoming_rate")) != flt(
								rate, d.precision("incoming_rate")
							):
								d.rate = rate
								frappe.msgprint(
									_(
										"Row {0}: Item rate has been updated as per valuation rate since its an internal stock transfer"
									).format(d.idx),
									alert=1,
								)

							d.discount_percentage = 0.0
							d.discount_amount = 0.0
							d.margin_rate_or_amount = 0.0

			elif self.get("return_against"):
				# Get incoming rate of return entry from reference document
				# based on original item cost as per valuation method
				d.incoming_rate = get_rate_for_return(
					self.doctype, self.name, d.item_code, self.return_against, item_row=d
				)

	def update_stock_ledger(self, allow_negative_stock=False):
		self.update_reserved_qty()
		self.make_packed_item_bundles()

		sl_entries = []
		# Loop over items and packed items table
		for d in self.get_item_list():
			if self.posts_stock_ledger_entry(d.item_code, d.qty):
				if flt(d.conversion_factor) == 0.0:
					d.conversion_factor = (
						get_conversion_factor(d.item_code, d.uom).get("conversion_factor") or 1.0
					)

				# On cancellation or return entry submission, make stock ledger entry for
				# target warehouse first, to update serial no values properly

				if d.warehouse and (
					(not cint(self.is_return) and self.docstatus == 1)
					or (cint(self.is_return) and self.docstatus == 2)
				):
					sl_entries.append(self.get_sle_for_source_warehouse(d))

				if d.target_warehouse:
					sl_entries.append(self.get_sle_for_target_warehouse(d))

				if d.warehouse and (
					(not cint(self.is_return) and self.docstatus == 2)
					or (cint(self.is_return) and self.docstatus == 1)
				):
					sl_entries.append(self.get_sle_for_source_warehouse(d))

		self.make_sl_entries(sl_entries, allow_negative_stock=allow_negative_stock)

	def posts_stock_ledger_entry(self, item_code, stock_qty) -> bool:
		"""Whether a row posts stock ledger entries: a row of a stock item whose stock qty is not 0."""
		return frappe.get_cached_value("Item", item_code, "is_stock_item") == 1 and bool(flt(stock_qty))

	def get_sle_for_source_warehouse(self, item_row):
		serial_and_batch_bundle = (
			item_row.serial_and_batch_bundle
			if not self.is_internal_transfer() or self.docstatus == 1
			else None
		)

		if self.is_internal_transfer():
			if serial_and_batch_bundle and self.docstatus == 1 and self.is_return:
				serial_and_batch_bundle = self.make_package_for_transfer(
					serial_and_batch_bundle, item_row.warehouse, type_of_transaction="Inward"
				)
			elif not serial_and_batch_bundle:
				serial_and_batch_bundle = frappe.db.get_value(
					"Stock Ledger Entry",
					{
						"voucher_detail_no": item_row.name,
						"warehouse": item_row.warehouse,
						"correction_of": ("is", "not set"),
					},
					"serial_and_batch_bundle",
				)

		sle = self.get_sl_entries(
			item_row,
			{
				"actual_qty": -1 * self.get_source_warehouse_ledger_qty(item_row),
				"incoming_rate": item_row.incoming_rate,
				"recalculate_rate": cint(self.is_return),
				"serial_and_batch_bundle": serial_and_batch_bundle,
			},
		)
		if item_row.target_warehouse and not cint(self.is_return):
			sle.dependant_sle_voucher_detail_no = item_row.name

		return sle

	def get_source_warehouse_ledger_qty(self, item_row) -> float:
		"""Stock qty an item row moves in its warehouse. A return puts back no more than its delivered
		row took out, less the row's other returns to any warehouse. A row with a package, a packed item
		and an internal transfer keep their own qty."""
		row = item_row.item_row
		if (
			not self.is_return
			or item_row.serial_and_batch_bundle
			or item_row.target_warehouse
			or row.doctype == "Packed Item"
		):
			return get_ledger_qty(item_row.qty)

		return self.get_return_stock_qty(row, row.qty, item_row.warehouse)

	def get_sle_for_target_warehouse(self, item_row):
		sle = self.get_sl_entries(
			item_row, {"actual_qty": get_ledger_qty(item_row.qty), "warehouse": item_row.target_warehouse}
		)

		if self.docstatus == 1:
			if not cint(self.is_return):
				sle.update({"incoming_rate": item_row.incoming_rate, "recalculate_rate": 1})
			else:
				sle.update({"outgoing_rate": item_row.incoming_rate})
				if item_row.warehouse:
					sle.dependant_sle_voucher_detail_no = item_row.name

			if item_row.serial_and_batch_bundle and not cint(self.is_return):
				type_of_transaction = "Inward"
				if cint(self.is_return):
					type_of_transaction = "Outward"

				sle["serial_and_batch_bundle"] = self.make_package_for_transfer(
					item_row.serial_and_batch_bundle,
					item_row.target_warehouse,
					type_of_transaction=type_of_transaction,
				)

		return sle

	def set_po_nos(self, for_validate=False):
		if self.doctype == "Sales Invoice" and hasattr(self, "items"):
			if for_validate and self.po_no:
				return
			self.set_pos_for_sales_invoice()
		if self.doctype == "Delivery Note" and hasattr(self, "items"):
			if for_validate and self.po_no:
				return
			self.set_pos_for_delivery_note()

	def set_pos_for_sales_invoice(self):
		po_nos = []
		if self.po_no:
			po_nos.append(self.po_no)
		self.get_po_nos("Sales Order", "sales_order", po_nos)
		self.get_po_nos("Delivery Note", "delivery_note", po_nos)
		self.po_no = ", ".join(list(set(x.strip() for x in ",".join(po_nos).split(","))))

	def set_pos_for_delivery_note(self):
		po_nos = []
		if self.po_no:
			po_nos.append(self.po_no)
		self.get_po_nos("Sales Order", "against_sales_order", po_nos)
		self.get_po_nos("Sales Invoice", "against_sales_invoice", po_nos)
		self.po_no = ", ".join(list(set(x.strip() for x in ",".join(po_nos).split(","))))

	def get_po_nos(self, ref_doctype, ref_fieldname, po_nos):
		doc_list = list(set(d.get(ref_fieldname) for d in self.items if d.get(ref_fieldname)))
		if doc_list:
			po_nos += [
				d.po_no
				for d in frappe.get_all(ref_doctype, "po_no", filters={"name": ("in", doc_list)})
				if d.get("po_no")
			]

	@frappe.whitelist()
	def process_item_selection(
		self, item_idx: int, reset_item_details: bool = False, parentfield: str = "items"
	):
		super().process_item_selection(item_idx, reset_item_details, parentfield)
		if item := self.get_selected_item_row(parentfield, item_idx):
			self.set_item_gross_profit(item)

	def set_gross_profit(self):
		for item in self.items:
			self.set_item_gross_profit(item)

	def set_item_gross_profit(self, item):
		if self.doctype not in ["Sales Order", "Quotation"]:
			return

		# stock_uom_rate is not reset yet when an item is selected
		rate = flt(item.rate) * flt(self.conversion_rate) / (flt(item.conversion_factor) or 1)
		item.gross_profit = flt(
			(rate - flt(item.valuation_rate)) * flt(item.stock_qty),
			self.precision("gross_profit", item),
		)

	def set_customer_address(self):
		address_dict = {
			"customer_address": "address_display",
			"shipping_address_name": "shipping_address",
			"company_address": "company_address_display",
			"dispatch_address_name": "dispatch_address",
		}

		for address_field, address_display_field in address_dict.items():
			if self.get(address_field):
				self.set(
					address_display_field, render_address(self.get(address_field), check_permissions=False)
				)

	def validate_for_duplicate_items(self):
		check_list, chk_dupl_itm = [], []
		if cint(frappe.get_single_value("Selling Settings", "allow_multiple_items")):
			return
		if self.doctype == "Sales Invoice" and (self.is_consolidated or self.is_debit_note):
			return
		if self.doctype == "POS Invoice":
			return

		items = [item.item_code for item in self.get("items")]
		item_stock_map = frappe._dict(
			frappe.get_all(
				"Item",
				filters={"item_code": ["in", items]},
				fields=["item_code", "is_stock_item"],
				as_list=True,
			)
		)

		for d in self.get("items"):
			if self.doctype == "Sales Invoice":
				stock_items = [
					d.item_code,
					d.description,
					d.warehouse,
					d.sales_order or d.delivery_note,
					d.batch_no or "",
				]
				non_stock_items = [d.item_code, d.description, d.sales_order or d.delivery_note]
			elif self.doctype == "Delivery Note":
				stock_items = [
					d.item_code,
					d.description,
					d.warehouse,
					d.against_sales_order or d.against_sales_invoice,
					d.batch_no or "",
				]
				non_stock_items = [
					d.item_code,
					d.description,
					d.against_sales_order or d.against_sales_invoice,
				]
			elif self.doctype in ["Sales Order", "Quotation"]:
				stock_items = [d.item_code, d.description, d.warehouse, ""]
				non_stock_items = [d.item_code, d.description]

			duplicate_items_msg = _("Item {0} entered multiple times.").format(frappe.bold(d.item_code))
			duplicate_items_msg += "<br><br>"
			duplicate_items_msg += _("Please enable {0} in {1} to allow same item in multiple rows").format(
				frappe.bold(_("Allow Item to Be Added Multiple Times in a Transaction")),
				get_link_to_form("Selling Settings", "Selling Settings"),
			)
			if item_stock_map.get(d.item_code):
				if stock_items in check_list:
					frappe.throw(duplicate_items_msg)
				else:
					check_list.append(stock_items)
			else:
				if non_stock_items in chk_dupl_itm:
					frappe.throw(duplicate_items_msg)
				else:
					chk_dupl_itm.append(non_stock_items)

	def validate_target_warehouse(self):
		items = self.get("items") + (self.get("packed_items") or [])

		for d in items:
			if d.get("target_warehouse") and d.get("warehouse") == d.get("target_warehouse"):
				warehouse = frappe.bold(d.get("target_warehouse"))
				frappe.throw(
					_(
						"Row {0}: Delivery Warehouse ({1}) and Customer Warehouse ({2}) can not be same"
					).format(d.idx, warehouse, warehouse)
				)

		if not self.get("is_internal_customer") and any(d.get("target_warehouse") for d in items):
			msg = _("Target Warehouse is set for some items but the customer is not an internal customer.")
			msg += " " + _("This {0} will be treated as material transfer.").format(_(self.doctype))
			frappe.msgprint(msg, alert=True)

	def validate_items(self):
		# validate items to see if they have is_sales_item enabled
		from erpnext.controllers.buying_controller import validate_item_type

		validate_item_type(self, "is_sales_item", "sales")

	def validate_sample_retention_warehouse(self):
		if self.get("is_return"):
			return

		sample_retention_warehouse = frappe.get_cached_value(
			"Company", self.company, "sample_retention_warehouse"
		)
		if not sample_retention_warehouse:
			return

		items = self.get("items") + (self.get("packed_items"))
		for item in items:
			if item.get("warehouse") == sample_retention_warehouse:
				frappe.throw(
					_("Row {0}: Cannot sell item {1} from Sample Retention Warehouse {2}").format(
						item.idx, frappe.bold(item.item_code), frappe.bold(sample_retention_warehouse)
					),
					title=_("Not Allowed"),
				)

	def update_stock_reservation_entries(self) -> None:
		"""Updates Delivered Qty in Stock Reservation Entries."""

		from erpnext.stock.doctype.packed_item.packed_item import get_order_packed_item_pairs
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			get_qty_up_to_rounding,
		)

		# Don't update Delivered Qty on Return.
		if self.is_return:
			return

		so_field = "sales_order" if self.doctype == "Sales Invoice" else "against_sales_order"

		bundle_rows = {packed_item.parent_detail_docname for packed_item in self.packed_items}
		items = [item for item in self.items if item.name not in bundle_rows]
		items_by_name = {item.name: item for item in self.items}
		# a component reserves against the order's packed row, whatever warehouse it is delivered from
		for packed_item, so_packed_item in get_order_packed_item_pairs(self):
			packed_item.set(so_field, items_by_name[packed_item.parent_detail_docname].get(so_field))
			packed_item.so_detail = so_packed_item.name
			items.append(packed_item)

		so_details = {item.so_detail for item in items if item.get(so_field) and item.so_detail}
		if self._action == "submit":
			open_reservations = get_open_reservations(so_details)
			for item in items:
				# Skip if `Sales Order` or `Sales Order Item` reference is not set.
				if not item.get(so_field) or not item.so_detail:
					continue

				sre_list = open_reservations.get((item.get(so_field), item.so_detail, item.warehouse))

				# Skip if no Stock Reservation Entries.
				if not sre_list:
					continue

				qty_to_deliver = item.get("stock_qty") or item.qty
				# shared by the row's reservations, so none counts a serial / batch qty twice
				delivered_serial_nos, delivered_batch_qty = get_delivered_serial_batch_for_reservation(item)
				for sre in sre_list:
					if qty_to_deliver <= 0:
						break

					sre_doc = frappe.get_doc("Stock Reservation Entry", sre)
					# an earlier row of the same order row may have delivered it in full
					if sre_doc.delivered_qty >= sre_doc.reserved_qty:
						continue

					qty_can_be_deliver = 0
					if sre_doc.reservation_based_on == "Serial and Batch":
						if sre_doc.has_serial_no:
							for entry in sre_doc.sb_entries:
								# a serial no delivered again after a return goes to a Qty reservation
								if entry.serial_no in delivered_serial_nos and not entry.delivered_qty:
									entry.delivered_qty = 1  # Qty will always be 0 or 1 for Serial No.
									entry.db_update()
									qty_can_be_deliver += 1
									delivered_serial_nos.remove(entry.serial_no)
						else:
							for entry in sre_doc.sb_entries:
								available_batch_qty = delivered_batch_qty.get(entry.batch_no, 0)
								if available_batch_qty > 0:
									pending_qty = entry.qty - entry.delivered_qty
									qty_from_batch = min(pending_qty, available_batch_qty)
									delivered_qty = get_qty_up_to_rounding(qty_from_batch, pending_qty)
									entry.delivered_qty += delivered_qty
									entry.db_update()
									qty_can_be_deliver += delivered_qty
									delivered_batch_qty[entry.batch_no] = available_batch_qty - qty_from_batch
									# the rounding that closes the entry uses none of the row's qty
									qty_to_deliver += delivered_qty - qty_from_batch
					else:
						# `Delivered Qty` should be less than or equal to `Reserved Qty`.
						qty_can_be_deliver = min(
							(sre_doc.reserved_qty - sre_doc.delivered_qty), qty_to_deliver
						)

					sre_doc.delivered_qty += qty_can_be_deliver
					sre_doc.db_update()

					# Update Stock Reservation Entry `Status` based on `Delivered Qty`.
					sre_doc.update_status()

					# Update Reserved Stock in Bin.
					sre_doc.update_reserved_stock_in_bin()
					sre_doc.update_reserved_qty_in_voucher(update_modified=False)

					qty_to_deliver -= qty_can_be_deliver

		if self._action == "cancel":
			order_rows = defaultdict(list)
			for item in items:
				# Skip if `Sales Order` or `Sales Order Item` reference is not set.
				if item.get(so_field) and item.so_detail:
					order_rows[(item.get(so_field), item.so_detail, item.warehouse)].append(item)

			other_deliveries = self.get_other_deliveries_of_order_rows(items)
			delivered_reservations = get_delivered_reservations(so_details)
			for (sales_order, so_detail, warehouse), rows in order_rows.items():
				give_back_stock_reservations(
					delivered_reservations[(sales_order, so_detail, warehouse)],
					rows,
					other_deliveries[(so_detail, warehouse)],
				)

	def get_other_deliveries_of_order_rows(self, items) -> defaultdict:
		"""Stock qty, serial nos and batch qty of the other submitted deliveries of the order rows, by row and warehouse."""
		deliveries = defaultdict(lambda: frappe._dict(qty=0.0, serial_nos=[], batch_qty=defaultdict(float)))
		so_details = {item.so_detail for item in items if item.get("so_detail")}
		if not so_details:
			return deliveries

		rows = []
		for doctype in ("Delivery Note", "Sales Invoice"):
			parent, child = frappe.qb.DocType(doctype), frappe.qb.DocType(f"{doctype} Item")
			query = (
				frappe.qb.from_(child)
				.join(parent)
				.on(parent.name == child.parent)
				.select(child.so_detail, child.warehouse, child.stock_qty, child.serial_and_batch_bundle)
				.where((parent.docstatus == 1) & (parent.is_return == 0) & child.so_detail.isin(so_details))
			)
			if doctype == self.doctype:
				query = query.where(parent.name != self.name)
			if doctype == "Sales Invoice":
				query = query.where(parent.update_stock == 1)
			rows += query.run(as_dict=True)

		bundles = {}
		for row in rows:
			delivery = deliveries[(row.so_detail, row.warehouse)]
			delivery.qty += flt(row.stock_qty)
			if row.serial_and_batch_bundle:
				bundles[row.serial_and_batch_bundle] = delivery

		entries = bundles and frappe.get_all(
			"Serial and Batch Entry",
			{"parent": ("in", list(bundles))},
			["parent", "serial_no", "batch_no", "qty"],
		)
		for entry in entries or []:
			delivery = bundles[entry.parent]
			if entry.serial_no:
				delivery.serial_nos.append(entry.serial_no)
			if entry.batch_no:
				delivery.batch_qty[entry.batch_no] += abs(flt(entry.qty))

		return deliveries

	def validate_against_pick_list_items(self):
		"""Refuse a row whose item is not the item picked on its Pick List row."""
		pick_list_items = {row.pick_list_item for row in self.items if row.pick_list_item}
		if not pick_list_items:
			return

		picked_items = dict(
			frappe.get_all(
				"Pick List Item",
				filters={"name": ("in", list(pick_list_items))},
				fields=["name", "item_code"],
				as_list=True,
			)
		)
		for row in self.items:
			picked_item = picked_items.get(row.pick_list_item)
			if picked_item and row.item_code != picked_item:
				frappe.throw(
					_("Row #{0}: Item {1} is not the item {2} picked in {3}.").format(
						row.idx, frappe.bold(row.item_code), frappe.bold(picked_item), row.against_pick_list
					)
				)

	def set_serial_and_batch_bundle_from_pick_list(self):
		from erpnext.stock.serial_batch_bundle import SerialBatchCreation

		for item in self.items:
			if item.use_serial_batch_fields or not item.against_pick_list or not self.get("update_stock", 1):
				continue

			if item.pick_list_item and not item.serial_and_batch_bundle:
				filters = {
					"item_code": item.item_code,
					"voucher_type": "Pick List",
					"voucher_no": item.against_pick_list,
					"voucher_detail_no": item.pick_list_item,
				}

				bundle_id = frappe.db.get_value("Serial and Batch Bundle", filters, "name")

				if bundle_id:
					package = SerialBatchCreation(
						{
							"type_of_transaction": "Outward",
							"serial_and_batch_bundle": bundle_id,
							"item_code": item.get("item_code"),
							"warehouse": item.get("warehouse"),
							"do_not_save": True,
						}
					).duplicate_package()

					remove_delivered_entries(package, item.pick_list_item)
					package.save()

					item.serial_and_batch_bundle = package.name

	def update_pick_list_status(self):
		from erpnext.stock.doctype.pick_list.pick_list import update_pick_list_status

		pick_lists = {row.against_pick_list for row in self.items if row.against_pick_list}
		for pick_list in pick_lists:
			update_pick_list_status(pick_list)


def remove_delivered_entries(package, pick_list_item):
	"""Drop the serial nos and batch qty that earlier deliveries of the pick list row took."""
	from erpnext.stock.doctype.pick_list.mapper import get_moved_entries

	delivered = get_moved_entries([pick_list_item]).get(pick_list_item, [])
	delivered_serial_nos = {row.serial_no for row in delivered if row.serial_no}
	delivered_batch_qty = defaultdict(float)
	for row in delivered:
		if row.batch_no and not row.serial_no:
			delivered_batch_qty[row.batch_no] += abs(row.qty)

	for row in list(package.entries):
		if row.serial_no:
			if row.serial_no in delivered_serial_nos:
				package.remove(row)
			continue

		taken = min(delivered_batch_qty[row.batch_no], abs(row.qty))
		delivered_batch_qty[row.batch_no] -= taken
		row.qty = flt(abs(row.qty) - taken, row.precision("qty"))
		if not row.qty:
			package.remove(row)


def get_posting_time(doc):
	"""Posting time as a timedelta, None when blank; midnight is a falsy timedelta(0)."""
	return None if doc.posting_time in (None, "") else to_timedelta(doc.posting_time)


def set_default_income_account_for_item(obj):
	"""Set income account as default for items in the transaction.

	Updates the item default income account for each item in the transaction
	if it differs from the company's default income account.

	Args:
	    obj: Transaction document containing items table with income_account field
	"""
	company_default = get_default_account(obj.company, INCOME)
	for d in sorted(obj.get("items", default=[]), key=lambda row: row.item_code or ""):
		income_account = getattr(d, "income_account", None)
		if d.item_code and income_account and income_account != company_default:
			set_item_default(d.item_code, obj.company, "income_account", income_account)


def get_serial_and_batch_bundle(
	child, parent, delivery_note_child=None, picked_serial_nos=None, picked_batches=None
):
	"""picked_serial_nos / picked_batches: what earlier rows took; extended with what is picked here."""
	from erpnext.stock.doctype.packed_item.packed_item import set_incoming_rate_from_bundle
	from erpnext.stock.serial_batch_bundle import SerialBatchCreation, add_picked_batches

	if parent.get("is_return") and parent.get("packed_items"):
		return

	if child.get("use_serial_batch_fields") or child.get("serial_no") or child.get("batch_no"):
		return

	if not frappe.get_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward"):
		return

	item_details = frappe.db.get_value("Item", child.item_code, ["has_serial_no", "has_batch_no"], as_dict=1)

	if not item_details.has_serial_no and not item_details.has_batch_no:
		return

	sn_doc = SerialBatchCreation(
		{
			"item_code": child.item_code,
			"warehouse": child.warehouse,
			"voucher_type": parent.doctype,
			"voucher_no": parent.name if parent.docstatus < 2 else None,
			"voucher_detail_no": delivery_note_child.name if delivery_note_child else child.name,
			"posting_datetime": get_combine_datetime(parent.posting_date, parent.posting_time),
			"qty": child.qty,
			"type_of_transaction": "Outward" if child.qty > 0 and parent.docstatus < 2 else "Inward",
			"company": parent.company,
			"do_not_submit": "True",
			"ignore_serial_nos": picked_serial_nos[child.item_code] if picked_serial_nos else None,
			"already_picked_batches": picked_batches,
		}
	)

	doc = sn_doc.make_serial_and_batch_bundle()
	child.db_set("serial_and_batch_bundle", doc.name)
	set_incoming_rate_from_bundle(child, doc)
	if picked_serial_nos is not None:
		picked_serial_nos[child.item_code].extend(
			d.serial_no for d in doc.get("entries") or [] if d.serial_no
		)
	if picked_batches is not None:
		add_picked_batches(picked_batches, doc.get("entries") or [])

	return doc.name


def get_open_reservations(so_details) -> defaultdict:
	"""Reservations of the order rows not yet delivered in full, by order, order row and warehouse."""
	if not so_details:
		return defaultdict(list)

	table = frappe.qb.DocType("Stock Reservation Entry")
	query = (
		frappe.qb.from_(table)
		.select(table.name, table.voucher_no, table.voucher_detail_no, table.warehouse)
		.where(
			(table.docstatus == 1)
			& (table.voucher_type == "Sales Order")
			& (table.voucher_detail_no.isin(so_details))
			& (table.delivered_qty < table.reserved_qty)
		)
		# serial and batch reservations first, so a qty one only takes what they did not match
		.orderby(table.reservation_based_on, order=Order.desc)
		.orderby(table.creation)
	)
	return group_by_order_row(query.run(as_dict=True))


def get_delivered_reservations(so_details) -> defaultdict:
	"""Reservations of the order rows with a delivered qty, by order, order row and warehouse."""
	if not so_details:
		return defaultdict(list)

	reservations = frappe.db.get_all(
		"Stock Reservation Entry",
		{
			"docstatus": 1,
			"voucher_type": "Sales Order",
			"voucher_detail_no": ["in", so_details],
			"status": ["in", ["Partially Delivered", "Delivered", "Partially Used", "Closed"]],
		},
		["name", "voucher_no", "voucher_detail_no", "warehouse"],
		order_by="creation",
	)
	return group_by_order_row(reservations)


def group_by_order_row(reservations) -> defaultdict:
	grouped = defaultdict(list)
	for sre in reservations:
		grouped[(sre.voucher_no, sre.voucher_detail_no, sre.warehouse)].append(sre.name)

	return grouped


def give_back_stock_reservations(sre_names, rows, other_deliveries) -> None:
	"""Give the cancelled rows' qty back to the reservations of their order row in a warehouse."""
	sre_docs = [frappe.get_doc("Stock Reservation Entry", name) for name in sre_names]
	if not sre_docs:
		return

	delivered_qty = {sre_doc.name: sre_doc.delivered_qty for sre_doc in sre_docs}
	qty_docs = [doc for doc in sre_docs if doc.reservation_based_on != "Serial and Batch"]
	for row in rows:
		give_back_row_qty(row, sre_docs, qty_docs, other_deliveries)

	# a delivery once counted on both kinds of reservation leaves more delivered than is still out
	if rows[0].doctype != "Packed Item":
		excess_qty = sum(doc.delivered_qty for doc in sre_docs) - other_deliveries.qty
		give_back_qty(
			qty_docs, flt(excess_qty, frappe.get_precision("Stock Reservation Entry", "delivered_qty"))
		)

	for sre_doc in sre_docs:
		if sre_doc.delivered_qty != delivered_qty[sre_doc.name]:
			sre_doc.db_update()
			sre_doc.update_status()
			sre_doc.update_reserved_stock_in_bin()
			sre_doc.update_reserved_qty_in_voucher(update_modified=False)


def give_back_row_qty(row, sre_docs, qty_docs, other_deliveries) -> None:
	"""Give back a cancelled row's qty: first the serial / batch qty that the order row's other
	deliveries do not hold, then Qty reservations, then the rest of its serial / batch qty."""
	qty = row.get("stock_qty") or row.qty
	serial_batch_docs = [doc for doc in sre_docs if doc.reservation_based_on == "Serial and Batch"]
	if not serial_batch_docs:
		give_back_qty(qty_docs, qty)
		return

	held_serial_nos, held_batch_qty = list(other_deliveries.serial_nos), other_deliveries.batch_qty.copy()
	serial_nos, batch_qty = get_delivered_serial_batch_for_reservation(row)
	for sre_doc in serial_batch_docs:
		qty -= give_back_serial_batch(sre_doc, serial_nos, batch_qty, qty, held_serial_nos, held_batch_qty)

	qty = give_back_qty(qty_docs, qty)
	for sre_doc in serial_batch_docs:
		qty -= give_back_serial_batch(sre_doc, serial_nos, batch_qty, qty)


def give_back_serial_batch(
	sre_doc, serial_nos, batch_qty, qty, held_serial_nos=None, held_batch_qty=None
) -> float:
	"""Give back up to `qty` of the serial / batch qty a cancelled row delivered on `sre_doc`; return the row qty used.

	The part of an entry that other deliveries still hold (`held_*`) is kept.
	"""
	from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import get_qty_up_to_rounding

	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	given_qty = 0
	for entry in sre_doc.sb_entries:
		qty_left = flt(qty - given_qty, precision)
		free_qty = entry.delivered_qty - get_held_qty(entry, held_serial_nos or [], held_batch_qty or {})
		if entry.serial_no:
			qty_to_give = undelivered_qty = (
				1 if entry.serial_no in serial_nos and free_qty and qty_left >= 1 else 0
			)
			if undelivered_qty:
				serial_nos.remove(entry.serial_no)
		else:
			# an entry with nothing to give back keeps its delivered qty as stored
			qty_to_give = min(free_qty, batch_qty.get(entry.batch_no, 0), qty_left)
			undelivered_qty = get_qty_up_to_rounding(qty_to_give, free_qty) if qty_to_give > 0 else 0
			if undelivered_qty > 0:
				batch_qty[entry.batch_no] -= qty_to_give

		if undelivered_qty > 0:
			entry.delivered_qty -= undelivered_qty
			entry.db_update()
			sre_doc.delivered_qty -= undelivered_qty
			# less than the qty given back when a delivery short of the entry by rounding closed it
			given_qty += qty_to_give

	return given_qty


def give_back_qty(sre_docs, qty: float) -> float:
	"""Give back up to `qty` from these Qty reservations, oldest first, and return the qty left."""
	for sre_doc in sre_docs:
		undelivered_qty = min(sre_doc.delivered_qty, max(qty, 0))
		sre_doc.delivered_qty -= undelivered_qty
		qty -= undelivered_qty
	return qty


def get_held_qty(entry, held_serial_nos: list, held_batch_qty: dict) -> float:
	"""Part of a reservation entry's delivered qty that other deliveries hold, taken from the held qty."""
	if entry.serial_no:
		if entry.delivered_qty and entry.serial_no in held_serial_nos:
			held_serial_nos.remove(entry.serial_no)
			return entry.delivered_qty
		return 0

	from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import get_qty_up_to_rounding

	held_qty = min(entry.delivered_qty, held_batch_qty.get(entry.batch_no, 0))
	if held_qty > 0:
		held_batch_qty[entry.batch_no] -= held_qty
		# a delivery short of the entry by rounding holds all of it
		held_qty = get_qty_up_to_rounding(held_qty, entry.delivered_qty)
	return held_qty


def get_delivered_serial_batch_for_reservation(item):
	"""Serial nos and per-batch qty delivered by a stock row.

	The detail may be stored in a Serial and Batch Bundle or directly in the row's
	``serial_no``/``batch_no`` fields (``use_serial_batch_fields``). Reading from whichever is
	present keeps the Stock Reservation Entry delivered-qty update independent of a bundle being
	created -- delivering reserved serial/batch stock used to crash when the row had no bundle.
	"""
	serial_nos, batch_qty = [], {}

	if item.get("serial_and_batch_bundle"):
		bundle = frappe.get_doc("Serial and Batch Bundle", item.serial_and_batch_bundle)
		for row in bundle.entries:
			if row.serial_no:
				serial_nos.append(row.serial_no)
			if row.batch_no:
				batch_qty[row.batch_no] = batch_qty.get(row.batch_no, 0) + abs(flt(row.qty))
	else:
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
		from erpnext.stock.serial_batch_identity import SerialBatchIdentity

		if item.get("serial_no"):
			serial_nos = SerialBatchIdentity("Serial No").resolve(
				item.item_code, get_serial_nos(item.serial_no), ignore_permissions=True
			)
		if item.get("batch_no"):
			batch_qty[item.batch_no] = abs(flt(item.get("stock_qty") or item.get("qty")))

	return serial_nos, batch_qty


def get_reserved_warehouses_by_order_row(so_details: list) -> dict:
	if not so_details:
		return {}

	sre = frappe.qb.DocType("Stock Reservation Entry")
	rows = (
		frappe.qb.from_(sre)
		.select(sre.voucher_detail_no, sre.warehouse)
		.where(
			(sre.docstatus == 1)
			& (sre.voucher_type == "Sales Order")
			& (sre.voucher_detail_no.isin(so_details))
			& (sre.delivered_qty < sre.reserved_qty)
		)
		.groupby(sre.voucher_detail_no, sre.warehouse)
		.orderby(Min(sre.creation))
	).run(as_dict=True)

	reserved_warehouses = {}
	for row in rows:
		reserved_warehouses.setdefault(row.voucher_detail_no, []).append(row.warehouse)

	return reserved_warehouses


def get_ledger_qty(qty) -> float:
	"""Stock qty as the stock ledger keeps balances, rounded to its precision."""
	return flt(qty, frappe.get_precision("Stock Ledger Entry", "actual_qty"))
