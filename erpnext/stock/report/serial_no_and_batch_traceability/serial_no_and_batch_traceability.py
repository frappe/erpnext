# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.query_builder.functions import Coalesce, CombineDatetime, IfNull, Min
from frappe.utils import flt
from pypika.terms import ExistsCriterion

from erpnext.stock.doctype.company_restriction.company_restriction import (
	get_allowed_companies_condition,
	get_allowed_masters_condition,
)
from erpnext.stock.doctype.stock_entry.services.serial_batch import get_fg_values
from erpnext.stock.report.utils import prepare_serial_batch_report
from erpnext.stock.utils import get_combine_datetime


def execute(filters: dict | None = None):
	report = ReportData(filters)
	report.validate_filters()
	data = report.get_data()
	has_serial_no, has_batch_no = check_has_serial_no_in_data(data)
	columns = report.get_columns(has_serial_no, has_batch_no)

	return prepare_serial_batch_report(columns, data)


def check_has_serial_no_in_data(data):
	has_serial_no = False
	has_batch_no = False

	for row in data:
		if row.get("serial_no"):
			has_serial_no = True
		if row.get("batch_no"):
			has_batch_no = True

		if has_serial_no and has_batch_no:
			break

	return has_serial_no, has_batch_no


PARTY_FIELDS = {
	"Purchase Receipt": "supplier",
	"Purchase Invoice": "supplier",
	"Delivery Note": "customer",
	"Sales Invoice": "customer",
	"Subcontracting Receipt": "supplier",
}

CONSUMPTION = "Material Consumption for Manufacture"

# the batch moves within stock, so the trace goes on from its next outward entry
TRANSFER_PURPOSES = ("Material Transfer", "Material Transfer for Manufacture", "Send to Subcontractor")


def get_ledger_creation(bundle):
	ledger = frappe.qb.DocType("Stock Ledger Entry")
	return (
		frappe.qb.from_(ledger)
		.select(Min(ledger.creation))
		.where((ledger.serial_and_batch_bundle == bundle) & (ledger.is_cancelled == 0))
	)


class ReportData:
	def __init__(self, filters):
		self.filters = filters
		self.doctype_name = self.get_doctype()
		self.mapped_fg_entries = {}
		self.loaded_receipts = set()
		self.receipt_rows = {}
		self.supplied_entries = defaultdict(list)
		self.receipt_goods = defaultdict(list)
		self.disassembled_parts = {}
		self.forward_trace_path = set()
		self.backward_trace_path = set()

	def validate_filters(self):
		if not self.filters.item_code and not self.filters.batches and not self.filters.serial_nos:
			frappe.throw(
				_("Please select at least one filter: Item Code, Batch, or Serial No."),
				title=_("Missing Filters"),
			)

	def get_data(self):
		result_data = []

		if self.filters.get("traceability_direction") in ["Backward", "Both"]:
			data = self.split_by_production_entries(self.get_serial_no_batches())
			source_data = self.prepare_source_data(data)

			# Prepare source data with raw materials
			for key in source_data:
				sabb_data = source_data[key]
				if sabb_data.reference_doctype not in ("Stock Entry", "Subcontracting Receipt"):
					continue

				self.set_backward_data(sabb_data)

			# Source data has all the details including raw materials
			self.parse_batch_details(source_data, result_data, "Backward")

		if self.filters.get("traceability_direction") in ["Forward", "Both"]:
			data = self.get_serial_no_batches()
			batch_details = frappe._dict({})
			for row in data:
				value = row.serial_no or row.batch_no
				self.set_forward_data(value, batch_details)

			self.parse_batch_details(batch_details, result_data, "Forward")

		return result_data

	def parse_batch_details(self, sabb_data_details, data, direction, indent=0, parties=None):
		if parties is None:
			parties = self.get_parties(sabb_data_details)

		for key in sabb_data_details:
			sabb = sabb_data_details[key]
			row = {
				"item_code": sabb.item_code,
				"batch_no": sabb.batch_no,
				"serial_no": sabb.serial_no,
				"warehouse": sabb.warehouse,
				"qty": sabb.qty,
				"reference_doctype": sabb.reference_doctype,
				"reference_name": sabb.reference_name,
				"item_name": sabb.item_name,
				"posting_datetime": sabb.posting_datetime,
				"indent": indent,
				"direction": direction,
				"is_estimated": sabb.get("is_estimated"),
				"batch_expiry_date": sabb.get("batch_expiry_date"),
				"warranty_expiry_date": sabb.get("warranty_expiry_date"),
				"amc_expiry_date": sabb.get("amc_expiry_date"),
			}

			if data and indent == 0:
				data.append({})

			row.update(parties.get((sabb.reference_doctype, sabb.reference_name), {}))

			data.append(row)

			raw_materials = sabb.get("raw_materials")
			if raw_materials:
				self.parse_batch_details(raw_materials, data, direction, indent + 1, parties)

		return data

	def get_parties(self, sabb_data_details):
		"""Party fields of each traced voucher, keyed by (doctype, name)."""
		names = defaultdict(set)
		self.collect_references(sabb_data_details, names)

		parties = self.get_stock_entry_parties(names["Stock Entry"])
		for doctype, party_field in PARTY_FIELDS.items():
			if not names[doctype] or not frappe.has_permission(doctype, "read"):
				continue

			for d in frappe.get_list(
				doctype, filters={"name": ("in", list(names[doctype]))}, fields=["name", party_field]
			):
				parties[(doctype, d.name)] = {party_field: d[party_field]}

		return parties

	def get_stock_entry_parties(self, names):
		"""Work order, and the customer of the Subcontracting Inward Order, of each Stock Entry."""
		if not names or not frappe.has_permission("Stock Entry", "read"):
			return {}

		stock_entries = frappe.get_list(
			"Stock Entry",
			filters={"name": ("in", list(names))},
			fields=["name", "work_order", "subcontracting_inward_order"],
		)
		inward_orders = {
			d.subcontracting_inward_order for d in stock_entries if d.subcontracting_inward_order
		}
		customers = {}
		if inward_orders and frappe.has_permission("Subcontracting Inward Order", "read"):
			customers = dict(
				frappe.get_list(
					"Subcontracting Inward Order",
					filters={"name": ("in", list(inward_orders))},
					fields=["name", "customer"],
					as_list=True,
				)
			)

		return {
			("Stock Entry", d.name): {
				"work_order": d.work_order,
				"customer": customers.get(d.subcontracting_inward_order),
			}
			for d in stock_entries
		}

	def collect_references(self, sabb_data_details, names):
		for sabb in sabb_data_details.values():
			names[sabb.reference_doctype].add(sabb.reference_name)
			if raw_materials := sabb.get("raw_materials"):
				self.collect_references(raw_materials, names)

	def split_by_production_entries(self, rows, before=None):
		production_entries = self.get_production_entries(
			[row.serial_no or row.batch_no for row in rows], before
		)

		result = []
		for row in rows:
			entries = production_entries.get(row.serial_no or row.batch_no)
			if not entries:
				result.append(row)
				continue

			# Recovery adds a source to a received batch without replacing its original receipt.
			original = (row.reference_doctype, row.reference_name)
			if (
				row.reference_name
				and original not in entries
				and all(purpose == "Disassemble" for purpose in entries.values())
			):
				result.append(row)

			for doctype, name in entries:
				result.append(frappe._dict(row, reference_doctype=doctype, reference_name=name))

		return result

	def get_production_entries(self, values, before):
		if not values:
			return {}

		sabb = frappe.qb.DocType("Serial and Batch Bundle")
		sabe = frappe.qb.DocType("Serial and Batch Entry")
		stock_entry = frappe.qb.DocType("Stock Entry")
		receipt = frappe.qb.DocType("Subcontracting Receipt")
		value_field = sabe.serial_no if self.doctype_name == "Serial No" else sabe.batch_no

		query = (
			frappe.qb.from_(sabb)
			.inner_join(sabe)
			.on(sabb.name == sabe.parent)
			.left_join(stock_entry)
			.on((sabb.voucher_type == "Stock Entry") & (stock_entry.name == sabb.voucher_no))
			.left_join(receipt)
			.on((sabb.voucher_type == "Subcontracting Receipt") & (receipt.name == sabb.voucher_no))
			.select(value_field.as_("value"), sabb.voucher_type, sabb.voucher_no, stock_entry.purpose)
			.where(
				(sabb.type_of_transaction == "Inward")
				& (sabb.is_cancelled == 0)
				& (sabe.docstatus == 1)
				# a return brings supplied materials back, it makes nothing
				& (
					stock_entry.purpose.isin(["Manufacture", "Repack", "Disassemble"])
					| (receipt.is_return == 0)
				)
				& (value_field.isin(values))
			)
			.orderby(sabb.posting_datetime)
		)

		if condition := get_allowed_companies_condition(sabb.company, "Serial and Batch Bundle"):
			query = query.where(condition)

		if before and before.posting_datetime:
			ledger = frappe.qb.DocType("Stock Ledger Entry")
			earlier = (
				frappe.qb.from_(ledger)
				.select(ledger.name)
				.where(
					(ledger.serial_and_batch_bundle == sabb.name)
					& (ledger.is_cancelled == 0)
					& (ledger.creation < before.ledger_creation)
				)
			)
			query = query.where(
				(sabb.posting_datetime < before.posting_datetime)
				| ((sabb.posting_datetime == before.posting_datetime) & ExistsCriterion(earlier))
			)

		production_entries = defaultdict(dict)
		for row in query.run(as_dict=True):
			production_entries[row.value][(row.voucher_type, row.voucher_no)] = row.purpose

		return production_entries

	def prepare_source_data(self, data):
		source_data = frappe._dict({})
		for row in data:
			key = (row.item_code, row.reference_name)

			value = row.serial_no or row.batch_no
			if value:
				key = (row.item_code, row.reference_name, value)

			sabb_details = self.get_data_from_sabb(row)
			row.update(sabb_details)

			if key not in source_data:
				row["raw_materials"] = frappe._dict({})
				source_data[key] = row

		return source_data

	def get_data_from_sabb(self, row):
		sabb = frappe.qb.DocType("Serial and Batch Bundle")
		sabb_entry = frappe.qb.DocType("Serial and Batch Entry")

		query = (
			frappe.qb.from_(sabb)
			.inner_join(sabb_entry)
			.on(sabb.name == sabb_entry.parent)
			.select(
				sabb_entry.qty,
				sabb_entry.warehouse,
				sabb_entry.posting_datetime,
				get_ledger_creation(sabb.name).as_("ledger_creation"),
			)
			.where(
				(sabb.voucher_type == row.reference_doctype)
				& (sabb.voucher_no == row.reference_name)
				& (sabb.is_cancelled == 0)
				& (sabb_entry.docstatus == 1)
			)
		)

		if row.batch_no:
			query = query.where(sabb_entry.batch_no == row.batch_no)
		else:
			query = query.where(sabb_entry.serial_no == row.serial_no)

		if condition := get_allowed_companies_condition(sabb.company, "Serial and Batch Bundle"):
			query = query.where(condition)

		results = query.run(as_dict=True)
		if not results:
			return {}

		return frappe._dict(results[0], qty=sum(flt(result.qty) for result in results))

	def set_backward_data(self, sabb_data, qty=None):
		if qty:
			sabb_data.qty = qty

		if "raw_materials" not in sabb_data:
			sabb_data.raw_materials = frappe._dict({})

		self.backward_trace_path.add(sabb_data.reference_name)
		try:
			materials = [
				material
				for material in self.get_materials(sabb_data)
				if not is_mapped_to_another_good(material, sabb_data)
			]
			for material in merge_split_parts(materials):
				self.add_backward_material(sabb_data, material)
		finally:
			self.backward_trace_path.discard(sabb_data.reference_name)

		return sabb_data

	def add_backward_material(self, sabb_data, material):
		# a share of an estimated qty is an estimate too
		material.is_estimated = material.is_estimated or sabb_data.get("is_estimated")

		# Recursive: batch has sub-components
		if material.serial_no or material.batch_no:
			self.set_backward_data_for_component(sabb_data, material)
			return

		sub_key = (material.item_code, material.name)
		if sub_key not in sabb_data.raw_materials:
			sabb_data.raw_materials[sub_key] = frappe._dict(
				{
					"item_code": material.item_code,
					"item_name": material.item_name,
					"qty": material.qty or material.quantity,
					"warehouse": material.warehouse,
					"is_estimated": material.is_estimated,
				}
			)

	def set_backward_data_for_component(self, sabb_data, material):
		value = material.serial_no or material.batch_no
		key = (material.item_code, material.reference_name, material.name, value)
		if key not in sabb_data.raw_materials:
			for idx, details in enumerate(self.get_component_sources(value, sabb_data)):
				sabb_data.raw_materials[key if idx == 0 else (*key, details.reference_name)] = details

		sources = [details for node_key, details in sabb_data.raw_materials.items() if node_key[:4] == key]
		produced_qty = sum(abs(flt(details.qty)) for details in sources)
		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		# entries that made the same serial / batch can't be told apart, unless all of it was used
		is_shared = len(sources) > 1 and flt(material.qty, precision) < flt(produced_qty, precision)
		for details in sources:
			share = abs(flt(details.qty)) / produced_qty if produced_qty else 1 / len(sources)
			details.is_estimated = material.is_estimated or is_shared
			self.set_backward_data(details, flt(material.qty) * share)

	def get_component_sources(self, value, before):
		details = self.get_serial_no_batches(value)
		if not details:
			inward_data = self.get_sabb_entries(value, "Inward")
			details = inward_data[-1] if inward_data else None

		if not details:
			return []

		sources = [
			source
			for source in self.split_by_production_entries([details], before)
			if source.reference_name not in self.backward_trace_path
		]
		if not sources and details.reference_name not in self.backward_trace_path:
			sources = [details]

		for source in sources:
			source.update(self.get_data_from_sabb(source))

		return sources

	def get_serial_no_batches(self, name=None):
		batches = self.filters.get("batches", [])
		serial_nos = self.filters.get("serial_nos", [])

		doctype = frappe.qb.DocType(self.doctype_name)
		query = frappe.qb.from_(doctype).select(
			doctype.reference_doctype,
			doctype.reference_name,
			doctype.item_name,
		)

		if self.doctype_name == "Batch":
			query = query.select(
				doctype.item.as_("item_code"),
				doctype.name.as_("batch_no"),
				doctype.expiry_date.as_("batch_expiry_date"),
			)
		else:
			query = query.select(
				doctype.item_code,
				doctype.name.as_("serial_no"),
				doctype.warranty_expiry_date,
				doctype.amc_expiry_date,
			)

		if name:
			query = query.where(doctype.name == name)
			data = query.run(as_dict=True)
			if not data or self.get_other_company_references(data):
				return {}
			return data[0]

		if batches and self.doctype_name == "Serial No":
			query = query.where(doctype.batch_no.isin(batches))
		elif batches:
			query = query.where(doctype.name.isin(batches))
		elif serial_nos:
			query = query.where(doctype.name.isin(serial_nos))

		if self.filters.get("item_code"):
			if self.doctype_name == "Serial No":
				query = query.where(doctype.item_code == self.filters.item_code)
			else:
				query = query.where(doctype.item == self.filters.item_code)

		item_field = doctype.item_code if self.doctype_name == "Serial No" else doctype.item
		if condition := get_allowed_masters_condition(item_field, "Item"):
			query = query.where(condition)

		number_field = doctype.serial_no if self.doctype_name == "Serial No" else doctype.batch_id
		rows = query.orderby(number_field).orderby(item_field).run(as_dict=True)
		hidden_references = self.get_other_company_references(rows)
		return [row for row in rows if (row.reference_doctype, row.reference_name) not in hidden_references]

	def get_other_company_references(self, rows):
		references = defaultdict(set)
		for row in rows:
			if row.reference_doctype and row.reference_name:
				references[row.reference_doctype].add(row.reference_name)

		hidden_references = set()
		for doctype, names in references.items():
			if not frappe.get_meta(doctype).has_field("company"):
				continue

			condition = get_allowed_companies_condition(frappe.qb.DocType(doctype).company, doctype)
			if not condition:
				continue

			allowed = frappe.get_all(
				doctype, filters=[{"name": ("in", list(names))}, condition], pluck="name"
			)
			hidden_references.update((doctype, name) for name in names.difference(allowed))

		return hidden_references

	def get_doctype(self):
		if self.filters.item_code:
			item_details = frappe.get_cached_value(
				"Item",
				self.filters.item_code,
				["has_batch_no", "has_serial_no"],
				as_dict=True,
			)

			if item_details.has_serial_no:
				return "Serial No"
			elif item_details.has_batch_no:
				return "Batch"

		elif self.filters.get("serial_nos"):
			return "Serial No"

		return "Batch"

	def get_materials(self, sabb_data):
		if sabb_data.reference_doctype == "Subcontracting Receipt":
			return self.get_supplied_materials(sabb_data)

		stock_entry = frappe.qb.DocType("Stock Entry")
		materials = self.get_material_rows(
			stock_entry.purpose.isin(["Manufacture", "Repack", "Disassemble"])
			& (stock_entry.name == sabb_data.reference_name)
		)
		if materials and materials[0].purpose == "Disassemble":
			# secondary items also go out of a Disassemble entry
			return self.get_disassembled_goods(sabb_data, [row for row in materials if row.is_finished_item])

		makes_other_goods = bool(materials) and len(get_fg_values(sabb_data.reference_name)) > 1
		for material in materials:
			material.qty = get_material_qty(material, sabb_data.qty, self.get_mapped_fg_batch_qty(material))
			material.is_estimated = makes_other_goods and not is_mapped(material)

		return materials + self.get_consumed_materials(sabb_data)

	def get_disassembled_goods(self, sabb_data, goods):
		"""Finished goods a Disassemble entry took apart, shared by the qty of the part it gave back."""
		parts = [
			part
			for part in self.get_disassembled_parts(sabb_data.reference_name)
			if part.item_code == sabb_data.item_code
		]
		value = sabb_data.serial_no or sabb_data.batch_no
		value_parts = [part for part in parts if value in (part.serial_no, part.batch_no)]
		if value_parts and all(is_mapped(part) for part in value_parts):
			return get_mapped_disassembled_goods(sabb_data, goods, parts, value_parts)

		# which units of the finished goods gave which part is not recorded
		is_estimated = len(parts) > 1 or len({good.serial_no or good.batch_no for good in goods}) > 1
		for good in goods:
			good.fg_completed_qty = sum(abs(flt(part.qty)) for part in parts)
			good.qty = get_material_qty(good, sabb_data.qty)
			good.is_estimated = is_estimated

		return goods

	def get_supplied_materials(self, sabb_data):
		"""Supplied items of the receipt rows that brought in the serial / batch, shared by each row's received qty."""
		rows = self.get_receipt_rows(sabb_data)
		made_qty = sum(row.made_qty for row in rows.values())
		if not made_qty:
			return []

		materials = {}
		for material in self.get_supplied_material_rows(sabb_data.reference_name, list(rows)):
			# a secondary item comes from every supplied item of its row, whichever finished good it maps to
			if rows[material.receipt_row].is_secondary:
				material.fg_serial_no = material.fg_batch_no = None

			# parts of a batch split between finished goods, which a secondary item takes together
			key = (
				material.name,
				material.serial_no,
				material.batch_no,
				material.fg_serial_no,
				material.fg_batch_no,
			)
			if key in materials:
				materials[key].quantity = flt(materials[key].quantity) + flt(material.quantity)
			else:
				materials[key] = material

		for material in materials.values():
			row = rows[material.receipt_row]
			material.fg_completed_qty = row.received_qty
			material.qty = get_material_qty(
				material, flt(sabb_data.qty) * row.made_qty / made_qty, row.made_qty
			)
			material.is_estimated = row.makes_other_goods and not is_mapped(material)

		return list(materials.values())

	def get_receipt_rows(self, sabb_data):
		"""Received qty of the serial / batch per receipt row, keyed by the row whose supplied items made it."""
		item = frappe.qb.DocType("Subcontracting Receipt Item")
		sabe = frappe.qb.DocType("Serial and Batch Entry")
		value_field = sabe.serial_no if sabb_data.serial_no else sabe.batch_no

		entries = (
			frappe.qb.from_(item)
			.inner_join(sabe)
			.on(
				(sabe.parent == item.serial_and_batch_bundle)
				| (sabe.parent == item.rejected_serial_and_batch_bundle)
			)
			.select(
				item.name,
				item.reference_name,
				item.secondary_item_type,
				item.qty,
				item.rejected_qty,
				item.conversion_factor,
				sabe.qty.as_("made_qty"),
			)
			.where(
				(item.parent == sabb_data.reference_name)
				& (item.item_code == sabb_data.item_code)
				& (sabe.docstatus == 1)
				& (value_field == (sabb_data.serial_no or sabb_data.batch_no))
			)
		).run(as_dict=True)

		rows, counted = {}, set()
		for entry in entries:
			# a secondary item comes from the supplied items of its finished good row
			main_row = entry.reference_name if entry.secondary_item_type else entry.name
			if not main_row:
				continue

			row = rows.setdefault(
				main_row,
				frappe._dict(made_qty=0, received_qty=0, is_secondary=bool(entry.secondary_item_type)),
			)
			row.made_qty += abs(flt(entry.made_qty))
			# a receipt row comes once for each of its accepted and rejected entries
			if entry.name not in counted:
				counted.add(entry.name)
				row.received_qty += (flt(entry.qty) + flt(entry.rejected_qty)) * (
					flt(entry.conversion_factor) or 1
				)

		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		for row in rows.values():
			row.makes_other_goods = flt(row.made_qty, precision) < flt(row.received_qty, precision)

		return rows

	def get_supplied_material_rows(self, receipt_name, receipt_rows):
		if not receipt_rows:
			return []

		receipt = frappe.qb.DocType("Subcontracting Receipt")
		supplied_item = frappe.qb.DocType("Subcontracting Receipt Supplied Item")
		sabb_entry = frappe.qb.DocType("Serial and Batch Entry")

		return (
			frappe.qb.from_(supplied_item)
			.inner_join(receipt)
			.on(receipt.name == supplied_item.parent)
			.left_join(sabb_entry)
			.on((supplied_item.serial_and_batch_bundle == sabb_entry.parent) & (sabb_entry.docstatus == 1))
			.select(
				receipt.supplier_warehouse.as_("warehouse"),
				supplied_item.rm_item_code.as_("item_code"),
				supplied_item.name,
				supplied_item.item_name,
				supplied_item.parenttype.as_("reference_doctype"),
				supplied_item.parent.as_("reference_name"),
				supplied_item.reference_name.as_("receipt_row"),
				supplied_item.consumed_qty.as_("row_qty"),
				sabb_entry.batch_no,
				sabb_entry.serial_no,
				sabb_entry.qty.as_("quantity"),
				sabb_entry.fg_serial_no,
				sabb_entry.fg_batch_no,
			)
			.where((supplied_item.parent == receipt_name) & supplied_item.reference_name.isin(receipt_rows))
		).run(as_dict=True)

	def get_consumed_materials(self, sabb_data):
		"""Materials of the work order's consumption entries up to the Manufacture, shared by every finished
		good made since: a consumption entry consumes for the finished goods still to be made."""
		work_order = self.get_work_order_of_finished_good(sabb_data)
		if not work_order:
			return []

		stock_entry = frappe.qb.DocType("Stock Entry")
		materials = self.get_material_rows(
			(stock_entry.purpose == CONSUMPTION)
			& (stock_entry.work_order == work_order.name)
			& (CombineDatetime(stock_entry.posting_date, stock_entry.posting_time) <= work_order.made_on)
		)
		if not materials:
			return []

		goods = self.get_work_order_finished_goods(
			work_order.name, min(row.entry_datetime for row in materials)
		)
		operations = self.get_job_card_operations({row.job_card for row in materials if row.job_card})
		# Count a consumption once per operation and item, even if it used several batches.
		consumptions = defaultdict(dict)
		for row in materials:
			key = (operations.get(row.job_card), row.item_code)
			consumptions[key][row.reference_name] = row

		for material in materials:
			key = (operations.get(material.job_card), material.item_code)
			eligible = [good for good in goods if good.made_on >= material.entry_datetime]
			produced = sum(flt(good.qty) for good in eligible)
			covered = sum(
				flt(row.fg_completed_qty)
				for row in consumptions[key].values()
				if row.entry_datetime >= material.entry_datetime
			)
			material.fg_completed_qty = max(covered, produced)
			material.qty = get_material_qty(material, sabb_data.qty)
			material.is_estimated = len({good.serial_no or good.batch_no for good in eligible}) > 1

		return materials

	def get_job_card_operations(self, job_cards):
		if not job_cards:
			return {}

		return dict(
			frappe.get_all(
				"Job Card",
				filters={"name": ("in", list(job_cards))},
				fields=["name", "operation_id"],
				as_list=True,
			)
		)

	def get_work_order_of_finished_good(self, sabb_data):
		if sabb_data.reference_doctype != "Stock Entry":
			return

		manufacture = frappe.db.get_value(
			"Stock Entry",
			{"name": sabb_data.reference_name, "purpose": "Manufacture"},
			["work_order", "posting_date", "posting_time"],
			as_dict=True,
		)
		if not manufacture or not manufacture.work_order:
			return

		work_order = frappe.db.get_value(
			"Work Order", manufacture.work_order, ["name", "production_item"], as_dict=True
		)
		if work_order.production_item == sabb_data.item_code:
			work_order.made_on = get_combine_datetime(manufacture.posting_date, manufacture.posting_time)
			return work_order

	def get_material_rows(self, condition):
		stock_entry = frappe.qb.DocType("Stock Entry")
		stock_entry_detail = frappe.qb.DocType("Stock Entry Detail")
		sabb_entry = frappe.qb.DocType("Serial and Batch Entry")

		query = (
			frappe.qb.from_(stock_entry)
			.inner_join(stock_entry_detail)
			.on(stock_entry.name == stock_entry_detail.parent)
			.left_join(sabb_entry)
			.on(
				(stock_entry_detail.serial_and_batch_bundle == sabb_entry.parent)
				& (sabb_entry.docstatus == 1)
			)
			.select(
				stock_entry_detail.s_warehouse.as_("warehouse"),
				stock_entry_detail.item_code,
				stock_entry_detail.name,
				stock_entry_detail.item_name,
				stock_entry_detail.parenttype.as_("reference_doctype"),
				stock_entry.name.as_("reference_name"),
				stock_entry.purpose,
				stock_entry_detail.is_finished_item,
				stock_entry_detail.qty.as_("row_qty"),
				stock_entry.fg_completed_qty,
				stock_entry.job_card,
				CombineDatetime(stock_entry.posting_date, stock_entry.posting_time).as_("entry_datetime"),
				sabb_entry.batch_no,
				sabb_entry.serial_no,
				sabb_entry.qty.as_("quantity"),
				sabb_entry.fg_serial_no,
				sabb_entry.fg_batch_no,
			)
			.where((stock_entry.docstatus == 1) & condition & (stock_entry_detail.s_warehouse.isnotnull()))
		)

		if company_condition := get_allowed_companies_condition(stock_entry.company, "Stock Entry"):
			query = query.where(company_condition)

		return query.run(as_dict=True)

	def get_mapped_fg_batch_qty(self, material):
		if not material.fg_batch_no or material.fg_serial_no:
			return 0

		return sum(
			abs(flt(entry.qty))
			for entry in self.get_mapped_fg_entries(material.reference_name, material.item_code)
			if entry.batch_no == material.fg_batch_no and not entry.serial_no
		)

	def set_forward_data(self, value, sabb_data, after=None):
		path_key = (value, after.reference_name if after else None)
		if path_key in self.forward_trace_path:
			return

		self.forward_trace_path.add(path_key)
		try:
			rows = self.get_sabb_entries(value, after=after)
			stock_entries = self.get_stock_entries(rows)
			self.load_receipts(rows)
			reconciled_qty = self.get_reconciled_qty(value, rows)
			for row in rows:
				if row.reference_doctype == "Stock Reconciliation":
					self.add_written_off_entry(row, sabb_data, reconciled_qty)
					continue

				if row.reference_doctype == "Subcontracting Receipt":
					self.add_subcontracted_goods(row, sabb_data)
					continue

				if row.reference_doctype != "Stock Entry":
					self.add_direct_outward_entry(row, sabb_data)
					continue

				ste = stock_entries.get(row.reference_name)
				if ste.purpose in ("Manufacture", "Repack"):
					self.process_manufacture_or_repack_entry(row, sabb_data, ste)
				elif ste.purpose == CONSUMPTION:
					self.add_consumed_material(row, sabb_data, ste.work_order)
				elif ste.purpose == "Disassemble" and self.is_taken_apart(row):
					self.add_disassembled_parts(row, sabb_data)
				elif ste.purpose not in TRANSFER_PURPOSES:
					# issued, sent to a customer, or a secondary item given up by a Disassemble
					self.add_direct_outward_entry(row, sabb_data)
		finally:
			self.forward_trace_path.discard(path_key)

	def get_stock_entries(self, rows):
		names = {row.reference_name for row in rows if row.reference_doctype == "Stock Entry"}
		if not names:
			return {}

		return {
			d.name: d
			for d in frappe.get_all(
				"Stock Entry", filters={"name": ("in", list(names))}, fields=["name", "purpose", "work_order"]
			)
		}

	def add_consumed_material(self, row, batch_details, work_order):
		"""Link a material consumed for a work order to every finished good the work order made since: a
		consumption entry consumes for the finished goods still to be made."""
		finished_goods = self.get_work_order_finished_goods(work_order, row.posting_datetime)
		if not finished_goods:
			self.add_direct_outward_entry(row, batch_details)
			return

		# which finished good row got which of several consumed serial / batch nos is not recorded
		is_estimated = (
			len(finished_goods) > 1 and count_values(self.get_consumed_entries(work_order, row.item_code)) > 1
		)
		raw_key = (row.item_code, row.reference_name, row.serial_no, row.batch_no)
		for fg_item in finished_goods:
			value = fg_item.serial_no or fg_item.batch_no
			key = (fg_item.item_code, fg_item.reference_name, value)
			if key in batch_details:
				batch_details[key].raw_materials[raw_key] = row
				if is_estimated:
					batch_details[key].is_estimated = 1
				continue

			fg_item.update(
				{
					"work_order": work_order,
					"indent": 0,
					"is_estimated": is_estimated,
					"raw_materials": frappe._dict({raw_key: row}),
				}
			)
			batch_details[key] = fg_item
			if value:
				self.set_forward_data(value, fg_item.raw_materials)

	def get_consumed_entries(self, work_order, item_code):
		stock_entry = frappe.qb.DocType("Stock Entry")
		stock_entry_detail = frappe.qb.DocType("Stock Entry Detail")
		return self.get_material_rows(
			(stock_entry.purpose == CONSUMPTION)
			& (stock_entry.work_order == work_order)
			& (stock_entry_detail.item_code == item_code)
		)

	def get_work_order_finished_goods(self, work_order, since):
		if not work_order:
			return []

		stock_entry = frappe.qb.DocType("Stock Entry")
		stock_entry_detail = frappe.qb.DocType("Stock Entry Detail")
		sabb = frappe.qb.DocType("Serial and Batch Bundle")
		sabe = frappe.qb.DocType("Serial and Batch Entry")
		production_item = frappe.db.get_value("Work Order", work_order, "production_item")

		query = (
			frappe.qb.from_(stock_entry)
			.inner_join(stock_entry_detail)
			.on(stock_entry.name == stock_entry_detail.parent)
			.left_join(sabb)
			.on(sabb.name == stock_entry_detail.serial_and_batch_bundle)
			.left_join(sabe)
			.on((sabe.parent == sabb.name) & (sabe.docstatus == 1))
			.select(
				stock_entry_detail.name,
				stock_entry_detail.item_code,
				stock_entry_detail.item_name,
				sabe.serial_no,
				sabe.batch_no,
				Coalesce(sabe.qty, stock_entry_detail.transfer_qty).as_("qty"),
				CombineDatetime(stock_entry.posting_date, stock_entry.posting_time).as_("made_on"),
				stock_entry_detail.parenttype.as_("reference_doctype"),
				stock_entry_detail.parent.as_("reference_name"),
				stock_entry_detail.t_warehouse.as_("warehouse"),
				sabb.posting_datetime,
			)
			.where(
				(stock_entry.docstatus == 1)
				& (stock_entry.purpose == "Manufacture")
				& (stock_entry.work_order == work_order)
				& (stock_entry_detail.is_finished_item == 1)
				& (stock_entry_detail.item_code == production_item)
				& (CombineDatetime(stock_entry.posting_date, stock_entry.posting_time) >= since)
			)
		)

		if condition := get_allowed_companies_condition(stock_entry.company, "Stock Entry"):
			query = query.where(condition)

		return query.run(as_dict=True)

	def add_subcontracted_goods(self, row, batch_details):
		"""Link a supplied material to the goods its receipt row brought in."""
		receipt_row = self.receipt_rows.get((row.reference_name, row.serial_and_batch_bundle))
		goods = [frappe._dict(good) for good in self.receipt_goods.get(receipt_row, ())]
		# a mapped material went into that finished good only, and into the row's secondary items
		if goods and is_mapped(row):
			goods = [good for good in goods if good.secondary_item_type or is_mapped_to(row, good)]
			if not goods:
				return

		# which good got which of several supplied serial / batch nos is not recorded
		shared_goods = get_shared_goods(goods)
		if shared_goods and count_values(self.get_supplied_entries(row, receipt_row)) > 1:
			for good in shared_goods:
				good.is_estimated = 1

		self.add_goods(row, batch_details, goods)

	def add_disassembled_parts(self, row, batch_details):
		"""Link a finished good to the parts its Disassemble entry gave back: the ones mapped to it, and the
		ones mapped to none."""
		all_parts = self.get_disassembled_parts(row.reference_name)
		parts = [part for part in all_parts if not is_mapped(part) or is_mapped_to(part, row)]
		# which of several finished goods gave which of several parts of an item is not recorded, unless mapped
		shared_items = {part.item_code for part in get_shared_goods(all_parts)}
		if shared_items and count_values(self.get_taken_apart_entries(row.reference_name)) > 1:
			for part in parts:
				part.is_estimated = not is_mapped(part) and part.item_code in shared_items

		self.add_goods(row, batch_details, parts)

	def add_goods(self, row, batch_details, goods):
		"""Link an outward serial / batch to the goods it went into, and trace each good forward."""
		if not goods:
			self.add_direct_outward_entry(row, batch_details)
			return

		raw_key = (row.item_code, row.reference_name, row.serial_no, row.batch_no)
		new_goods = []
		for good in goods:
			key = (
				good.item_code,
				good.reference_doctype,
				good.reference_name,
				good.serial_no or good.batch_no,
			)
			if key not in batch_details:
				good.update({"indent": 0, "raw_materials": frappe._dict(), "entries": set()})
				batch_details[key] = good
				new_goods.append(good)

			batch_details[key].raw_materials[raw_key] = row
			if good.get("is_estimated"):
				batch_details[key].is_estimated = 1
			add_good_part(batch_details[key], good)

		for good in new_goods:
			if value := good.serial_no or good.batch_no:
				# a part given back keeps its serial / batch no, which went out before
				self.set_forward_data(value, good.raw_materials, after=good)

	def get_supplied_entries(self, row, receipt_row):
		return self.supplied_entries[(receipt_row, row.item_code)]

	def load_receipts(self, rows):
		"""Load supplied bundles and their outputs once per receipt."""
		receipts = {row.reference_name for row in rows if row.reference_doctype == "Subcontracting Receipt"}
		receipts -= self.loaded_receipts
		if not receipts:
			return

		self.loaded_receipts.update(receipts)
		supplied = frappe.qb.DocType("Subcontracting Receipt Supplied Item")
		sabe = frappe.qb.DocType("Serial and Batch Entry")
		entries = (
			frappe.qb.from_(supplied)
			.inner_join(sabe)
			.on((sabe.parent == supplied.serial_and_batch_bundle) & (sabe.docstatus == 1))
			.select(
				supplied.parent,
				supplied.reference_name,
				supplied.rm_item_code,
				sabe.parent.as_("bundle"),
				sabe.serial_no,
				sabe.batch_no,
			)
			.where(supplied.parent.isin(list(receipts)))
		).run(as_dict=True)
		for entry in entries:
			self.receipt_rows[(entry.parent, entry.bundle)] = entry.reference_name
			self.supplied_entries[(entry.reference_name, entry.rm_item_code)].append(entry)

		item = frappe.qb.DocType("Subcontracting Receipt Item")

		goods = (
			frappe.qb.from_(item)
			.left_join(sabe)
			.on(
				(
					(sabe.parent == item.serial_and_batch_bundle)
					| (sabe.parent == item.rejected_serial_and_batch_bundle)
				)
				& (sabe.docstatus == 1)
			)
			.select(
				item.name,
				item.reference_name.as_("main_row"),
				item.item_code,
				item.item_name,
				item.secondary_item_type,
				item.parenttype.as_("reference_doctype"),
				item.parent.as_("reference_name"),
				Coalesce(sabe.warehouse, item.warehouse).as_("warehouse"),
				sabe.serial_no,
				sabe.batch_no,
				Coalesce(sabe.qty, (item.qty + item.rejected_qty) * Coalesce(item.conversion_factor, 1)).as_(
					"qty"
				),
				Coalesce(sabe.name, item.name).as_("entry"),
				sabe.posting_datetime,
				get_ledger_creation(sabe.parent).as_("ledger_creation"),
			)
			.where(item.parent.isin(list(receipts)))
		).run(as_dict=True)

		for good in goods:
			self.receipt_goods[good.main_row or good.name].append(good)

	def is_taken_apart(self, row):
		"""Whether the outward row is a finished good its Disassemble entry took apart."""
		return bool(
			frappe.db.exists(
				"Stock Entry Detail",
				{"parent": row.reference_name, "item_code": row.item_code, "is_finished_item": 1},
			)
		)

	def get_taken_apart_entries(self, stock_entry):
		"""Serial and batch entries of the finished goods a Disassemble entry took apart, on every row."""
		item = frappe.qb.DocType("Stock Entry Detail")
		sabe = frappe.qb.DocType("Serial and Batch Entry")
		return (
			frappe.qb.from_(item)
			.inner_join(sabe)
			.on(sabe.parent == item.serial_and_batch_bundle)
			.select(sabe.serial_no, sabe.batch_no)
			.where((item.parent == stock_entry) & (item.is_finished_item == 1))
		).run(as_dict=True)

	def get_disassembled_parts(self, stock_entry):
		"""Serial / batch tracked parts a Disassemble entry gave back."""
		if stock_entry not in self.disassembled_parts:
			self.disassembled_parts[stock_entry] = self.get_disassembled_part_rows(stock_entry)

		# callers change the rows they get
		return [frappe._dict(part) for part in self.disassembled_parts[stock_entry]]

	def get_disassembled_part_rows(self, stock_entry):
		item = frappe.qb.DocType("Stock Entry Detail")
		sabe = frappe.qb.DocType("Serial and Batch Entry")

		return (
			frappe.qb.from_(item)
			.inner_join(sabe)
			.on((sabe.parent == item.serial_and_batch_bundle) & (sabe.docstatus == 1))
			.select(
				item.item_code,
				item.item_name,
				item.parenttype.as_("reference_doctype"),
				item.parent.as_("reference_name"),
				sabe.warehouse,
				sabe.serial_no,
				sabe.batch_no,
				sabe.qty,
				sabe.fg_serial_no,
				sabe.fg_batch_no,
				sabe.name.as_("entry"),
				sabe.posting_datetime,
				get_ledger_creation(sabe.parent).as_("ledger_creation"),
			)
			.where(
				(item.parent == stock_entry)
				& (IfNull(item.t_warehouse, "") != "")
				& (item.is_finished_item == 0)
			)
		).run(as_dict=True)

	def get_reconciled_qty(self, value, rows):
		"""Qty of the serial / batch no each Stock Reconciliation in rows put back, by voucher, warehouse and serial no."""
		if not any(row.reference_doctype == "Stock Reconciliation" for row in rows):
			return {}

		reconciled_qty = defaultdict(float)
		for row in self.get_sabb_entries(value, "Inward"):
			if row.reference_doctype == "Stock Reconciliation":
				reconciled_qty[(row.reference_name, row.warehouse, row.serial_no)] += flt(row.qty)

		return reconciled_qty

	def add_written_off_entry(self, row, batch_details, reconciled_qty):
		"""A Stock Reconciliation takes out the whole serial / batch and puts back its new qty: show what it wrote off."""
		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		reconciled = reconciled_qty.get((row.reference_name, row.warehouse, row.serial_no), 0)
		written_off_qty = flt(-flt(row.qty) - reconciled, precision)
		if written_off_qty > 0:
			self.add_direct_outward_entry(frappe._dict(row, qty=-written_off_qty), batch_details)

	def add_direct_outward_entry(self, row, batch_details):
		key = (row.item_code, row.reference_name, row.warehouse, row.serial_no, row.batch_no)
		if key in batch_details:
			existing = batch_details[key]
			existing.qty = flt(existing.qty + row.qty, frappe.get_precision("Serial and Batch Entry", "qty"))
		else:
			row["indent"] = 0
			batch_details[key] = row

	def get_sabb_entries(self, value, type_of_transaction=None, after=None):
		if not type_of_transaction:
			type_of_transaction = "Outward"

		SABB = frappe.qb.DocType("Serial and Batch Bundle")
		SABE = frappe.qb.DocType("Serial and Batch Entry")
		SLE = frappe.qb.DocType("Stock Ledger Entry")
		# only bundles that moved stock, not those of a Pick List or a POS Invoice not yet consolidated
		posted = (
			frappe.qb.from_(SLE)
			.select(SLE.name)
			.where((SLE.serial_and_batch_bundle == SABB.name) & (SLE.is_cancelled == 0))
		)

		if after:
			posted = posted.where(
				(SLE.posting_datetime > after.posting_datetime)
				| ((SLE.posting_datetime == after.posting_datetime) & (SLE.creation > after.ledger_creation))
			)

		query = (
			frappe.qb.from_(SABB)
			.inner_join(SABE)
			.on(SABB.name == SABE.parent)
			.select(
				SABB.name.as_("serial_and_batch_bundle"),
				SABB.voucher_type.as_("reference_doctype"),
				SABB.voucher_no.as_("reference_name"),
				SABE.batch_no,
				SABE.serial_no,
				SABE.qty,
				SABB.item_code,
				SABB.item_name,
				SABB.posting_datetime,
				SABB.warehouse,
				SABE.fg_serial_no,
				SABE.fg_batch_no,
			)
			.where(
				(SABB.is_cancelled == 0)
				& (SABE.docstatus == 1)
				& (SABB.type_of_transaction == type_of_transaction)
				& ExistsCriterion(posted)
			)
			.orderby(SABB.posting_datetime)
		)

		query = query.where((SABE.serial_no == value) | (SABE.batch_no == value))

		if condition := get_allowed_companies_condition(SABB.company, "Serial and Batch Bundle"):
			query = query.where(condition)

		return query.run(as_dict=True)

	def process_manufacture_or_repack_entry(self, row, batch_details, ste):
		if ste and ste.purpose in ["Manufacture", "Repack"]:
			fg_item = self.get_finished_item_from_stock_entry(row.reference_name)
			if not fg_item:
				return

			mapped_fg_entries = self.get_mapped_fg_entries(row.reference_name, row.item_code)
			fg_value = row.fg_serial_no or row.fg_batch_no
			if fg_value:
				# the finished good row that produced the mapped serial / batch
				fg_entries = [
					entry
					for entry in mapped_fg_entries
					if (row.fg_serial_no and entry.serial_no == row.fg_serial_no)
					or (row.fg_batch_no and entry.batch_no == row.fg_batch_no)
				]
				if fg_entries:
					fg_item = self.get_finished_item_from_stock_entry(
						row.reference_name, fg_entries[0].detail_name
					)

			serial_no, batch_no = self.get_serial_batch_no(fg_item.serial_and_batch_bundle)
			# Consumption entries and the Manufacture can both use the same batch.
			output = fg_value if mapped_fg_entries else serial_no or batch_no
			key = (fg_item.item_code, row.reference_name, output)

			if key not in batch_details:
				if fg_value:
					serial_no, batch_no = row.fg_serial_no, row.fg_batch_no
					fg_item.qty = sum(abs(entry.qty) for entry in fg_entries) or fg_item.qty
				elif mapped_fg_entries:
					# unmapped raw materials of a partly mapped entry: only the unmapped production
					serial_no, batch_no = None, None
					fg_item.qty -= sum(
						abs(entry.qty) for entry in mapped_fg_entries if entry.detail_name == fg_item.name
					)

				fg_item.update(
					{
						"work_order": ste.work_order,
						"posting_datetime": row.posting_datetime,
						"serial_no": serial_no,
						"batch_no": batch_no,
						"indent": 0,
						"warehouse": fg_item.warehouse,
						"raw_materials": frappe._dict(
							{(row.item_code, row.reference_name, row.serial_no, row.batch_no): row}
						),
					}
				)
				batch_details[key] = fg_item
				if serial_no or batch_no:
					self.set_forward_data(serial_no or batch_no, fg_item.raw_materials)
			else:
				batch_details[key].raw_materials[
					(row.item_code, row.reference_name, row.serial_no, row.batch_no)
				] = row

	def get_finished_item_from_stock_entry(self, reference_name, detail_name=None):
		filters = {"parent": reference_name, "is_finished_item": 1}
		if detail_name:
			filters["name"] = detail_name

		return frappe.db.get_value(
			"Stock Entry Detail",
			filters,
			[
				"name",
				"item_code",
				"item_name",
				"serial_and_batch_bundle",
				"qty",
				"parenttype as reference_doctype",
				"parent as reference_name",
				"t_warehouse as warehouse",
			],
			as_dict=True,
		)

	def get_mapped_fg_entries(self, stock_entry, item_code):
		"""Finished good serial / batch entries of the stock entry that this raw material item is mapped to."""
		if (stock_entry, item_code) in self.mapped_fg_entries:
			return self.mapped_fg_entries[(stock_entry, item_code)]

		sed = frappe.qb.DocType("Stock Entry Detail")
		sabe = frappe.qb.DocType("Serial and Batch Entry")

		mapped_values = (
			frappe.qb.from_(sed)
			.inner_join(sabe)
			.on(sed.serial_and_batch_bundle == sabe.parent)
			.select(sabe.fg_serial_no, sabe.fg_batch_no)
			.distinct()
			.where(
				(sed.parent == stock_entry)
				& (sed.item_code == item_code)
				& (sed.is_finished_item == 0)
				& (sabe.fg_serial_no.isnotnull() | sabe.fg_batch_no.isnotnull())
			)
		).run(as_dict=True)

		mapped_entries = []
		if mapped_values:
			serial_nos = {row.fg_serial_no for row in mapped_values if row.fg_serial_no}
			batch_nos = {row.fg_batch_no for row in mapped_values if row.fg_batch_no}

			fg_entries = (
				frappe.qb.from_(sed)
				.inner_join(sabe)
				.on(sed.serial_and_batch_bundle == sabe.parent)
				.select(sed.name.as_("detail_name"), sabe.serial_no, sabe.batch_no, sabe.qty)
				.where((sed.parent == stock_entry) & (sed.is_finished_item == 1))
			).run(as_dict=True)

			mapped_entries = [
				entry
				for entry in fg_entries
				if (entry.serial_no and entry.serial_no in serial_nos)
				or (not entry.serial_no and entry.batch_no in batch_nos)
			]

		self.mapped_fg_entries[(stock_entry, item_code)] = mapped_entries
		return mapped_entries

	def get_bundle_entries(self, serial_and_batch_bundle):
		return frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": serial_and_batch_bundle},
			fields=["batch_no", "serial_no"],
		)

	def get_serial_batch_no(self, serial_and_batch_bundle):
		sabb_details = self.get_bundle_entries(serial_and_batch_bundle)

		# a bundle with several serial / batch nos can't be pinned to one of them
		serial_nos = {row.serial_no for row in sabb_details}
		batch_nos = {row.batch_no for row in sabb_details}
		return (
			serial_nos.pop() if len(serial_nos) == 1 else None,
			batch_nos.pop() if len(batch_nos) == 1 else None,
		)

	def get_columns(self, has_serial_no=None, has_batch_no=None):
		columns = [
			{
				"fieldname": "item_code",
				"label": _("Item Code"),
				"fieldtype": "Link",
				"options": "Item",
				"width": 180,
			},
			{
				"fieldname": "item_name",
				"label": _("Item Name"),
				"fieldtype": "Data",
				"width": 120,
			},
		]

		if has_serial_no:
			columns.append(
				{
					"fieldname": "serial_no",
					"label": _("Serial No"),
					"fieldtype": "Link",
					"options": "Serial No",
					"width": 120,
				}
			)

		if has_batch_no:
			columns.extend(
				[
					{
						"fieldname": "batch_no",
						"label": _("Batch No"),
						"fieldtype": "Link",
						"options": "Batch",
						"width": 120,
					},
					{
						"fieldname": "batch_expiry_date",
						"label": _("Batch Expiry Date"),
						"fieldtype": "Date",
						"width": 150,
					},
				]
			)

		columns.extend(
			[
				{
					"fieldname": "qty",
					"label": _("Quantity"),
					"fieldtype": "Float",
					"width": 90,
				},
				{
					"fieldname": "reference_doctype",
					"label": _("Voucher Type"),
					"fieldtype": "Link",
					"options": "DocType",
					"width": 130,
				},
				{
					"fieldname": "reference_name",
					"label": _("Source Document No"),
					"fieldtype": "Dynamic Link",
					"options": "reference_doctype",
					"width": 200,
				},
				{
					"fieldname": "warehouse",
					"label": _("Warehouse"),
					"fieldtype": "Link",
					"options": "Warehouse",
					"width": 120,
				},
				{
					"fieldname": "posting_datetime",
					"label": _("Posting Datetime"),
					"fieldtype": "Datetime",
					"width": 120,
				},
				{
					"fieldname": "work_order",
					"label": _("Work Order"),
					"fieldtype": "Link",
					"options": "Work Order",
					"width": 160,
				},
			]
		)

		# a customer also supplies material, to a Subcontracting Inward Order
		columns.extend(
			[
				{
					"fieldname": "supplier",
					"label": _("Supplier"),
					"fieldtype": "Link",
					"options": "Supplier",
					"width": 150,
				},
				{
					"fieldname": "customer",
					"label": _("Customer"),
					"fieldtype": "Link",
					"options": "Customer",
					"width": 150,
				},
			]
		)

		if has_serial_no:
			columns.extend(
				[
					{
						"fieldname": "warranty_expiry_date",
						"label": _("Warranty Expiry (Serial)"),
						"fieldtype": "Date",
						"width": 200,
					},
					{
						"fieldname": "amc_expiry_date",
						"label": _("AMC Expiry (Serial)"),
						"fieldtype": "Date",
						"width": 160,
					},
				]
			)

		return columns


def is_mapped_to_another_good(material, good):
	"""Whether the material is mapped to another finished good serial / batch of the same entry."""
	if material.fg_serial_no:
		return material.fg_serial_no != good.serial_no
	return bool(material.fg_batch_no) and material.fg_batch_no != good.batch_no


def merge_split_parts(materials):
	"""One material per row and serial / batch no: the parts of a batch split between finished goods that
	went into the same good add up."""
	merged = {}
	for material in materials:
		key = (
			material.item_code,
			material.reference_name,
			material.name,
			material.serial_no,
			material.batch_no,
		)
		if key not in merged:
			merged[key] = material
			continue

		part = merged[key]
		part.qty = flt(part.qty) + flt(material.qty)
		part.quantity = flt(part.quantity) + flt(material.quantity)
		part.is_estimated = part.is_estimated or material.is_estimated

	return list(merged.values())


def get_shared_goods(goods):
	"""Goods of an item that came in more than one serial / batch no."""
	values = defaultdict(set)
	for good in goods:
		if good.serial_no or good.batch_no:
			values[good.item_code].add(good.serial_no or good.batch_no)

	return [good for good in goods if len(values[good.item_code]) > 1]


def count_values(rows):
	"""Number of different serial / batch nos in rows."""
	return len({row.serial_no or row.batch_no for row in rows if row.serial_no or row.batch_no})


def get_mapped_disassembled_goods(sabb_data, goods, parts, value_parts):
	"""Finished goods a part was mapped to: each gets the qty of its share of the part, by the qty of the
	parts of the item that came out of it, mapped to it or not."""
	value_entries = {part.entry for part in value_parts}
	value_qty, item_qty = defaultdict(float), defaultdict(float)
	for part in parts:
		fg_value = part.fg_serial_no or part.fg_batch_no
		item_qty[fg_value] += abs(flt(part.qty))
		if part.entry in value_entries:
			value_qty[fg_value] += abs(flt(part.qty))

	total_qty = sum(value_qty.values())
	part_qty = sum(abs(flt(part.qty)) for part in parts)
	unmapped = any(not is_mapped(part) for part in parts)
	fg_qty = sum(abs(flt(good.quantity)) for good in goods)
	goods = [good for good in goods if (good.serial_no or good.batch_no) in value_qty]
	for good in goods:
		fg_value = good.serial_no or good.batch_no
		good.fg_completed_qty = item_qty[fg_value]
		if unmapped:
			good.fg_completed_qty = max(good.fg_completed_qty, part_qty * abs(flt(good.quantity)) / fg_qty)
		good.qty = get_material_qty(good, flt(sabb_data.qty) * value_qty[fg_value] / total_qty)
		good.is_estimated = sabb_data.get("is_estimated")

	return goods


def is_mapped(material):
	return bool(material.fg_serial_no or material.fg_batch_no)


def is_mapped_to(material, good):
	"""Whether the material is mapped to the good: by its serial no, or by its batch no when it has none."""
	if material.fg_serial_no:
		return material.fg_serial_no == good.serial_no
	return not good.serial_no and material.fg_batch_no == good.batch_no


def get_material_qty(material, fg_qty, mapped_fg_qty=0):
	if material.serial_no or material.fg_serial_no:
		return abs(flt(material.quantity))

	if material.fg_batch_no:
		return abs(flt(material.quantity)) * (
			flt(fg_qty) / mapped_fg_qty if fg_qty and mapped_fg_qty else 1.0
		)

	ratio = flt(fg_qty) / (flt(material.fg_completed_qty) or flt(fg_qty)) if fg_qty else 1.0

	if material.batch_no:
		return abs(flt(material.quantity)) * ratio

	return flt(material.row_qty) * ratio


def add_good_part(good, part):
	"""Count each part of a good once, such as its accepted and rejected parts or the receipt rows that made it."""
	if part.entry in good.entries:
		return

	if good.entries:
		good.qty = flt(good.qty) + flt(part.qty)
		# the forward trace follows the serial / batch no, not the warehouse
		if good.warehouse != part.warehouse:
			good.warehouse = None

	good.entries.add(part.entry)
