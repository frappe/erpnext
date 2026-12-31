# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.desk.query_report import get_filtered_data
from frappe.query_builder import Case
from frappe.query_builder.functions import Coalesce, CombineDatetime, IfNull, Min
from frappe.utils import flt
from pypika.terms import ExistsCriterion, Field

from erpnext.stock.doctype.company_restriction.company_restriction import (
	get_allowed_companies_condition,
	get_allowed_masters_condition,
)
from erpnext.stock.report.utils import prepare_serial_batch_report


def execute(filters: dict | None = None):
	report = ReportData(filters)
	report.validate_filters()
	data = report.get_data()
	has_serial_no, has_batch_no = check_has_serial_no_in_data(data)
	columns = report.get_columns(has_serial_no, has_batch_no)

	return prepare_serial_batch_report(columns, hide_unreadable_parties(columns, data))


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
	"Purchase Receipt": ["supplier"],
	"Purchase Invoice": ["supplier"],
	"Stock Entry": ["work_order", "subcontracting_inward_order"],
	"Subcontracting Inward Order": ["customer"],
	"Delivery Note": ["customer"],
	"Sales Invoice": ["customer"],
	"Subcontracting Receipt": ["supplier"],
}

CONSUMPTION = "Material Consumption for Manufacture"

# key of the parts that are mapped to no finished good
UNMAPPED = (None, None)

# the batch moves within stock, so the trace goes on from its next outward entry
TRANSFER_PURPOSES = ("Material Transfer", "Material Transfer for Manufacture", "Send to Subcontractor")


def hide_unreadable_parties(columns, data):
	"""Blank the party of vouchers the user cannot read."""
	# user permissions first: they drop a row by its party
	data = get_filtered_data("Serial and Batch Bundle", columns, data, frappe.session.user)

	for doctype in PARTY_FIELDS:
		rows = [row for row in data if row.get("reference_doctype") == doctype]
		parties = get_voucher_parties(doctype, {row["reference_name"] for row in rows})
		for row in rows:
			row.update({"work_order": None, "supplier": None, "customer": None})
			row.update(parties.get(row["reference_name"], {}))

	return data


def get_voucher_parties(doctype, names, ignore_permissions=False):
	"""Party fields of each voucher. A Stock Entry has the customer of its Subcontracting Inward Order."""
	if not names or not (ignore_permissions or frappe.has_permission(doctype, "read")):
		return {}

	vouchers = frappe.get_list(
		doctype,
		filters={"name": ("in", list(names))},
		fields=["name", *PARTY_FIELDS[doctype]],
		ignore_permissions=ignore_permissions,
	)
	parties = {voucher.pop("name"): voucher for voucher in vouchers}

	if doctype == "Stock Entry":
		orders = {party.get("subcontracting_inward_order") for party in parties.values()} - {None, ""}
		customers = get_voucher_parties("Subcontracting Inward Order", orders, ignore_permissions)
		for party in parties.values():
			party.update(customers.get(party.pop("subcontracting_inward_order", None), {}))

	return parties


def get_ledger_creation(bundle):
	ledger = frappe.qb.DocType("Stock Ledger Entry")
	return (
		frappe.qb.from_(ledger)
		.select(Min(ledger.creation))
		.where((ledger.serial_and_batch_bundle == bundle) & (ledger.is_cancelled == 0))
	)


def get_reference(row):
	return row.reference_doctype, row.reference_name


def add_original_sources(sources, original):
	"""Recovery adds a source to a received batch without replacing its original receipt."""
	if any(source.purpose != "Disassemble" for source in sources):
		return sources

	if sources:
		references = {get_reference(source) for source in sources}
		original = [row for row in original if row.reference_name and get_reference(row) not in references]

	return [*original, *sources]


def get_source_entry(sources, entry):
	"""The source that is the Manufacture entry a Disassemble was made against."""
	return next((source for source in sources if entry and source.reference_name == entry), None)


def is_posted_before(source, before):
	if not (source.posting_datetime and before.posting_datetime):
		return True

	is_same_time = source.posting_datetime == before.posting_datetime
	if is_same_time and source.ledger_creation and before.ledger_creation:
		return source.ledger_creation < before.ledger_creation

	return source.posting_datetime <= before.posting_datetime


class ReportData:
	def __init__(self, filters):
		self.filters = filters
		self.doctype_name = self.get_doctype()
		self.value_field = "serial_no" if self.doctype_name == "Serial No" else "batch_no"
		self.mapped_fg_entries = {}
		self.consumed_materials = {}
		self.work_order_consumption = {}
		self.work_order_inputs = {}
		self.required_items = {}
		self.component_sources = {}
		self.inward_entries = {}
		self.voucher_materials = {}
		self.entry_outputs = {}
		self.outputs_by_value = {}
		self.secondary_item_qty = {}
		self.has_consumption = {}
		self.finished_goods = {}
		self.receipt_entries = {}
		self.loaded_receipts = set()
		self.receipt_rows = {}
		self.supplied_entries = defaultdict(list)
		self.receipt_goods = defaultdict(list)
		self.disassembled_parts = {}
		self.forward_trace_path = set()
		self.backward_trace_path = {}

	def validate_filters(self):
		if not self.filters.item_code and not self.filters.batches and not self.filters.serial_nos:
			frappe.throw(
				_("Please select at least one filter: Item Code, Batch, or Serial No."),
				title=_("Missing Filters"),
			)

	def get_data(self):
		result_data = []

		if self.filters.get("traceability_direction") in ["Backward", "Both"]:
			data = self.split_by_production_entries(self.get_serial_no_batches(), self.value_field)
			if self.value_field == "serial_no":
				# one unit: the trace of its last Disassemble holds the earlier ones
				last = {row.serial_no: row for row in data if row.purpose == "Disassemble"}
				data = [row for row in data if row.purpose != "Disassemble" or row is last[row.serial_no]]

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
				self.set_forward_data(value, batch_details, "serial_no" if row.serial_no else "batch_no")

			self.parse_batch_details(batch_details, result_data, "Forward")

		return result_data

	def parse_batch_details(self, sabb_data_details, data, direction, indent=0, parties=None):
		if parties is None:
			parties = self.get_parties(sabb_data_details)

		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		for key in sabb_data_details:
			sabb = sabb_data_details[key]
			row = {
				"item_code": sabb.item_code,
				"batch_no": sabb.batch_no,
				"serial_no": sabb.serial_no,
				"warehouse": sabb.warehouse,
				"qty": flt(sabb.qty, precision),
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

		parties = {}
		for doctype in PARTY_FIELDS:
			vouchers = get_voucher_parties(doctype, names[doctype], ignore_permissions=True)
			parties.update({(doctype, name): party for name, party in vouchers.items()})

		return parties

	def collect_references(self, sabb_data_details, names):
		for sabb in sabb_data_details.values():
			names[sabb.reference_doctype].add(sabb.reference_name)
			if raw_materials := sabb.get("raw_materials"):
				self.collect_references(raw_materials, names)

	def split_by_production_entries(self, rows, value_field):
		production_entries = self.get_production_entries([row[value_field] for row in rows], value_field)

		result = []
		for row in rows:
			sources = [
				frappe._dict(row, reference_doctype=doctype, reference_name=name, purpose=purpose)
				for (doctype, name), purpose in production_entries.get(row[value_field], {}).items()
			]
			result.extend(add_original_sources(sources, [row]))

		return result

	def get_production_entries(self, values, value_field):
		if not values:
			return {}

		sabb = frappe.qb.DocType("Serial and Batch Bundle")
		sabe = frappe.qb.DocType("Serial and Batch Entry")
		stock_entry = frappe.qb.DocType("Stock Entry")
		receipt = frappe.qb.DocType("Subcontracting Receipt")

		query = (
			frappe.qb.from_(sabb)
			.inner_join(sabe)
			.on(sabb.name == sabe.parent)
			.left_join(stock_entry)
			.on((sabb.voucher_type == "Stock Entry") & (stock_entry.name == sabb.voucher_no))
			.left_join(receipt)
			.on((sabb.voucher_type == "Subcontracting Receipt") & (receipt.name == sabb.voucher_no))
			.select(
				sabe[value_field].as_("value"),
				sabb.voucher_type.as_("reference_doctype"),
				sabb.voucher_no.as_("reference_name"),
				stock_entry.purpose,
				get_ledger_creation(sabb.name).as_("ledger_creation"),
			)
			.where(
				(sabb.type_of_transaction == "Inward")
				& (sabb.is_cancelled == 0)
				& (sabe.docstatus == 1)
				# a return brings supplied materials back, it makes nothing
				& (
					stock_entry.purpose.isin(["Manufacture", "Repack", "Disassemble"])
					| (receipt.is_return == 0)
				)
				& (sabe[value_field].isin(values))
			)
			.orderby(sabb.posting_datetime)
			.orderby(Field("ledger_creation"))
		)

		if condition := get_allowed_companies_condition(sabb.company, "Serial and Batch Bundle"):
			query = query.where(condition)

		production_entries = defaultdict(dict)
		for row in self.get_visible_rows(query.run(as_dict=True)):
			production_entries[row.value][(row.reference_doctype, row.reference_name)] = row.purpose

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
				# a Repack can take out the batch it brings in
				& (sabb.type_of_transaction == "Inward")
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

		self.backward_trace_path[sabb_data.reference_name] = (
			("serial_no", sabb_data.serial_no) if sabb_data.serial_no else ("batch_no", sabb_data.batch_no)
		)
		try:
			materials = [
				material
				for material in self.get_materials(sabb_data)
				if not is_mapped_to_another_good(material, sabb_data)
			]
			for material in merge_split_parts(materials):
				self.add_backward_material(sabb_data, material)
		finally:
			self.backward_trace_path.pop(sabb_data.reference_name)

		return sabb_data

	def add_backward_material(self, sabb_data, material):
		# a share of an estimated qty is an estimate too
		material.is_estimated = (
			material.is_estimated or sabb_data.get("is_estimated") or is_guessed_share(material, sabb_data)
		)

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
		if key in sabb_data.raw_materials:
			sources = [
				details for node_key, details in sabb_data.raw_materials.items() if node_key[:4] == key
			]
		else:
			sources = self.get_component_sources(
				value, "serial_no" if material.serial_no else "batch_no", before=material
			)
			for idx, details in enumerate(sources):
				sabb_data.raw_materials[key if idx == 0 else (*key, details.reference_name)] = details

		produced_qty = sum(abs(flt(details.qty)) for details in sources)
		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		# entries that made the same serial / batch can't be told apart, unless all of it was used
		is_shared = len(sources) > 1 and flt(material.qty, precision) != flt(produced_qty, precision)
		for details in sources:
			share = abs(flt(details.qty)) / produced_qty if produced_qty else 1 / len(sources)
			details.is_estimated = material.is_estimated or is_shared
			self.set_backward_data(details, flt(material.qty) * share)

	def get_component_sources(self, value, value_field, before):
		"""Vouchers that made the component before it was consumed, else the one it first came in with, except
		those being traced."""
		key = (value_field, value)
		if key not in self.component_sources:
			self.component_sources[key] = self.load_component_sources(value, value_field)

		made, original = self.component_sources[key]
		if value_field == "batch_no" and key in self.backward_trace_path.values():
			# the trace above already shows every Disassemble that gave the batch back
			made = [source for source in made if source.purpose != "Disassemble"]

		sources = (
			add_original_sources(
				self.get_earlier_sources(made, before), self.get_earlier_sources(original, before)
			)
			or self.get_earlier_sources(self.get_inward_entries(value, value_field), before)[:1]
			# consumed before any of it was in stock
			or [source for source in original if source.reference_name not in self.backward_trace_path]
		)
		if maker := get_source_entry(sources, before.source_stock_entry):
			# the goods of that entry; a serial no is the same unit when a Disassemble gave it back since
			sources = [
				source
				for source in sources
				if source is maker
				or (
					value_field == "serial_no"
					and source.purpose == "Disassemble"
					and is_posted_before(maker, source)
				)
			]

		if value_field == "serial_no":
			# one unit, which came in last with its latest source
			sources = sources[-1:]

		# callers change the sources they get
		return [frappe._dict(source) for source in sources]

	def get_earlier_sources(self, sources, before):
		return [
			source
			for source in sources
			if source.reference_name not in self.backward_trace_path and is_posted_before(source, before)
		]

	def get_inward_entries(self, value, value_field):
		key = (value_field, value)
		if key not in self.inward_entries:
			self.inward_entries[key] = self.get_visible_rows(
				self.get_sabb_entries(value, "Inward", value_field)
			)

		return self.inward_entries[key]

	def load_component_sources(self, value, value_field):
		# the masters are those of the traced type, and a serial no and a batch can share a name
		details = self.get_serial_no_batches(value) if value_field == self.value_field else None
		if not details:
			inward_data = self.get_inward_entries(value, value_field)
			details = frappe._dict(inward_data[0]) if inward_data else None

		if not details:
			return [], []

		made = self.split_by_production_entries([details], value_field)
		original = [source for source in made if get_reference(source) == get_reference(details)]
		if not original:
			original = [details]

		for source in made if original[0] in made else [*made, details]:
			source.update(self.get_data_from_sabb(source))

		return made, original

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
			data = self.get_visible_rows(query.run(as_dict=True))
			return data[0] if data else {}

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
		return self.get_visible_rows(query.orderby(number_field).orderby(item_field).run(as_dict=True))

	def get_visible_rows(self, rows):
		"""Rows whose voucher is not of a company the user cannot see."""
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

		materials = [frappe._dict(row) for row in self.get_voucher_materials(sabb_data)]
		if materials and materials[0].purpose == "Disassemble":
			# secondary items also go out of a Disassemble entry
			return self.get_disassembled_goods(sabb_data, [row for row in materials if row.is_finished_item])

		materials += [frappe._dict(row) for row in self.get_consumed_materials(sabb_data)]
		if not materials:
			return []

		finished_qty = self.get_finished_qty(sabb_data)
		if finished_qty is None:
			return self.get_secondary_item_materials(sabb_data, materials)

		value_field = "serial_no" if sabb_data.serial_no else "batch_no"
		for material in materials:
			material.qty = get_material_qty(material, finished_qty, self.get_mapped_fg_batch_qty(material))
			is_shared = value_field in material.shared_fields and not is_mapped(material)
			material.is_estimated = is_shared or material.is_left_over

		return materials

	def get_secondary_item_materials(self, sabb_data, materials):
		"""Everything the run consumed, whichever finished good it is mapped to, shared by the secondary item's
		own qty. Its serial nos stay whole."""
		item_qty = self.get_secondary_item_qty(sabb_data.reference_name, sabb_data.item_code)
		value_qty = sum(flt(output.qty) for output in self.get_traced_outputs(sabb_data))
		# the batch can hold units of another source too
		traced_qty = min(flt(sabb_data.qty), value_qty)
		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		# which of the materials a part of the item came from is not recorded
		is_part = flt(traced_qty, precision) < flt(item_qty, precision)
		for material in materials:
			# a consumption entry can cover the runs of several Manufacture entries
			covered_qty = flt(material.fg_completed_qty)
			run_qty = flt(material.run_qty) or covered_qty
			fg_qty = traced_qty * (run_qty / covered_qty if covered_qty else 1)

			material.fg_serial_no = material.fg_batch_no = None
			material.fg_completed_qty = item_qty
			material.qty = get_material_qty(material, None if material.serial_no else fg_qty)
			material.is_estimated = is_part or flt(run_qty, precision) < flt(covered_qty, precision)

		return materials

	def get_secondary_item_qty(self, entry_name, item_code):
		key = (entry_name, item_code)
		if key not in self.secondary_item_qty:
			self.secondary_item_qty[key] = sum(
				flt(output.qty)
				for output in self.get_entry_outputs(entry_name)
				if output.item_code == item_code and not output.is_finished_item
			)

		return self.secondary_item_qty[key]

	def get_finished_qty(self, good):
		"""Qty of the finished units in the good, None for a secondary item. A batch can hold both, and a part of
		it has a share of each."""
		outputs = self.get_traced_outputs(good)
		finished_qty = sum(flt(output.qty) for output in outputs if output.is_finished_item)
		if not finished_qty:
			return None

		made_qty = sum(flt(output.qty) for output in outputs)
		if finished_qty < made_qty:
			# units lost in the process also used materials, and can come back as scrap
			process_loss_qty = frappe.db.get_value("Stock Entry", good.reference_name, "process_loss_qty")
			finished_qty = min(finished_qty + flt(process_loss_qty), made_qty)

		# the batch can hold units of another source too
		return min(flt(good.qty), made_qty) * finished_qty / made_qty

	def get_traced_outputs(self, good):
		"""Outputs of the good's entry with its serial no or batch no."""
		value_field = "serial_no" if good.serial_no else "batch_no"
		outputs = self.get_outputs_by_value(good.reference_name)
		return outputs.get((good.item_code, value_field, good[value_field]), [])

	def get_outputs_by_value(self, entry_name):
		if entry_name not in self.outputs_by_value:
			outputs = defaultdict(list)
			for output in self.get_entry_outputs(entry_name):
				for value_field in ("serial_no", "batch_no"):
					outputs[(output.item_code, value_field, output[value_field])].append(output)

			self.outputs_by_value[entry_name] = outputs

		return self.outputs_by_value[entry_name]

	def get_finished_outputs(self, entry_name):
		return [output for output in self.get_entry_outputs(entry_name) if output.is_finished_item]

	def get_entry_outputs(self, entry_name):
		"""Finished goods and secondary items the entry made, by serial no and batch no."""
		if entry_name not in self.entry_outputs:
			item = frappe.qb.DocType("Stock Entry Detail")
			sabe = frappe.qb.DocType("Serial and Batch Entry")

			self.entry_outputs[entry_name] = (
				frappe.qb.from_(item)
				.left_join(sabe)
				.on((sabe.parent == item.serial_and_batch_bundle) & (sabe.docstatus == 1))
				.select(
					item.name.as_("detail_name"),
					item.item_code,
					item.is_finished_item,
					sabe.serial_no,
					sabe.batch_no,
					Coalesce(sabe.qty, item.transfer_qty).as_("qty"),
				)
				.where(
					(item.parent == entry_name)
					& (IfNull(item.t_warehouse, "") != "")
					& (IfNull(item.s_warehouse, "") == "")
				)
			).run(as_dict=True)

		return self.entry_outputs[entry_name]

	def get_voucher_materials(self, sabb_data):
		key = (sabb_data.reference_doctype, sabb_data.reference_name)
		if key not in self.voucher_materials:
			self.voucher_materials[key] = (
				self.get_supplied_material_rows(sabb_data.reference_name)
				if sabb_data.reference_doctype == "Subcontracting Receipt"
				else self.get_entry_material_rows(sabb_data.reference_name)
			)

		return self.voucher_materials[key]

	def get_entry_material_rows(self, entry_name):
		stock_entry = frappe.qb.DocType("Stock Entry")
		materials = self.get_material_rows(
			stock_entry.purpose.isin(["Manufacture", "Repack", "Disassemble"])
			& (stock_entry.name == entry_name)
		)
		goods = self.get_finished_outputs(entry_name) if materials else []
		shared_fields = get_shared_fields(goods)
		made_qty = sum(flt(good.qty) for good in goods)
		for material in materials:
			# an entry without a BOM does not say for how many goods it was
			material.fg_completed_qty = flt(material.fg_completed_qty) or made_qty
			material.shared_fields = shared_fields

		return materials

	def get_disassembled_goods(self, sabb_data, goods):
		"""Finished goods a Disassemble entry took apart, shared by the qty of the part it gave back."""
		parts = [
			part
			for part in self.get_disassembled_parts(sabb_data.reference_name)
			if part.item_code == sabb_data.item_code
		]
		value_field = "serial_no" if sabb_data.serial_no else "batch_no"
		value_parts = [part for part in parts if part[value_field] == sabb_data[value_field]]
		if value_parts and all(is_mapped(part) for part in value_parts):
			return get_mapped_disassembled_goods(sabb_data, goods, parts, value_parts)

		# which units of the finished goods gave which part is not recorded
		is_estimated = any(
			len({row.serial_no or row.batch_no for row in rows}) > 1 for rows in (parts, goods)
		)
		part_qty = sum(abs(flt(part.qty)) for part in parts)
		share = flt(sabb_data.qty) / part_qty if part_qty else 1
		for good in goods:
			good.qty = abs(flt(good.quantity or good.row_qty)) * share
			good.is_estimated = is_estimated

		return goods

	def get_supplied_materials(self, sabb_data):
		"""Supplied items of the receipt rows that brought in the serial / batch, shared by each row's received qty."""
		rows = self.get_receipt_rows(sabb_data)
		made_qty = sum(row.made_qty for row in rows.values())
		if not made_qty:
			return []

		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		is_whole = flt(sabb_data.qty, precision) >= flt(made_qty, precision)
		# which receipt row a part of the batch came from is not recorded
		is_part = len(rows) > 1 and flt(sabb_data.qty, precision) != flt(made_qty, precision)
		materials = [
			frappe._dict(row) for row in self.get_voucher_materials(sabb_data) if row.receipt_row in rows
		]
		for material in materials:
			row = rows[material.receipt_row]
			# traced by batch, a material mapped to a serial no of the batch went into the batch
			if material.fg_serial_no and not sabb_data.serial_no and material.fg_serial_no in row.serial_nos:
				material.fg_serial_no, material.fg_batch_no = None, sabb_data.batch_no
			# a secondary item comes from every supplied item of its row, whichever finished good it maps to
			if row.is_secondary and not is_mapped_to(material, sabb_data):
				material.fg_serial_no = material.fg_batch_no = None

			material.fg_completed_qty = row.received_qty
			fg_qty = min(flt(sabb_data.qty), made_qty) * row.made_qty / made_qty
			if material.serial_no and row.is_secondary and (is_whole or not row.has_finished_units):
				# a secondary item came from every serial no
				fg_qty = None
			material.qty = get_material_qty(material, fg_qty, row.made_qty)
			material.is_estimated = is_part or (row.makes_other_goods and not is_mapped(material))

		return materials

	def get_receipt_rows(self, sabb_data):
		"""Received qty of the serial / batch per receipt row, keyed by the row whose supplied items made it."""
		entries = self.get_receipt_entries(sabb_data.reference_name)
		value_field = "serial_no" if sabb_data.serial_no else "batch_no"

		rows, counted = {}, set()
		for entry in entries.get((sabb_data.item_code, value_field, sabb_data[value_field]), ()):
			# a secondary item comes from the supplied items of its finished good row
			main_row = entry.reference_name or entry.name
			row = rows.setdefault(
				main_row,
				frappe._dict(made_qty=0, received_qty=0, serial_nos=set(), is_secondary=False),
			)
			# one batch can hold both the finished good and a secondary item of its row
			row.is_secondary = row.is_secondary or bool(entry.reference_name)
			row.has_finished_units = row.has_finished_units or not entry.reference_name
			row.made_qty += abs(flt(entry.made_qty))
			row.serial_nos.add(entry.serial_no)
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

	def get_receipt_entries(self, receipt_name):
		"""Serial and batch entries the receipt brought in, by item and by serial no and batch no."""
		if receipt_name not in self.receipt_entries:
			entries = defaultdict(list)
			for entry in self.get_receipt_entry_rows(receipt_name):
				for value_field in ("serial_no", "batch_no"):
					entries[(entry.item_code, value_field, entry[value_field])].append(entry)

			self.receipt_entries[receipt_name] = entries

		return self.receipt_entries[receipt_name]

	def get_receipt_entry_rows(self, receipt_name):
		item = frappe.qb.DocType("Subcontracting Receipt Item")
		sabe = frappe.qb.DocType("Serial and Batch Entry")

		return (
			frappe.qb.from_(item)
			.inner_join(sabe)
			.on(
				(sabe.parent == item.serial_and_batch_bundle)
				| (sabe.parent == item.rejected_serial_and_batch_bundle)
			)
			.select(
				item.name,
				item.item_code,
				item.reference_name,
				item.qty,
				item.rejected_qty,
				item.conversion_factor,
				sabe.serial_no,
				sabe.batch_no,
				sabe.qty.as_("made_qty"),
			)
			.where((item.parent == receipt_name) & (sabe.docstatus == 1))
		).run(as_dict=True)

	def get_supplied_material_rows(self, receipt_name):
		receipt = frappe.qb.DocType("Subcontracting Receipt")
		supplied_item = frappe.qb.DocType("Subcontracting Receipt Supplied Item")
		sabb_entry = frappe.qb.DocType("Serial and Batch Entry")

		query = (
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
				sabb_entry.posting_datetime,
				get_ledger_creation(sabb_entry.parent).as_("ledger_creation"),
				sabb_entry.fg_serial_no,
				sabb_entry.fg_batch_no,
			)
			.where(supplied_item.parent == receipt_name)
		)

		if condition := get_allowed_companies_condition(receipt.company, "Subcontracting Receipt"):
			query = query.where(condition)

		return query.run(as_dict=True)

	def get_consumed_materials(self, sabb_data):
		"""Materials of the work order's consumption entries that went into the finished good or secondary item."""
		key = get_reference(sabb_data)
		if key not in self.consumed_materials:
			self.consumed_materials[key] = self.get_consumption_before(*key)

		return self.consumed_materials[key]

	def get_consumption_before(self, doctype, entry_name):
		"""Consumption for the work order's finished good up to the Manufacture entry that made it."""
		work_order = doctype == "Stock Entry" and frappe.db.get_value(
			"Stock Entry", {"name": entry_name, "purpose": "Manufacture"}, "work_order"
		)
		materials = self.get_work_order_consumption(work_order) if work_order else []
		if not materials:
			return []

		# an entry that made a semi-finished good used none of it
		goods = self.get_work_order_finished_goods(work_order)
		made = get_made_qty([good for good in goods if good.reference_name == entry_name])
		return [
			frappe._dict(material, run_qty=run_qty)
			for made_on, run_qty in made.items()
			for material in materials
			if material.entry_datetime <= made_on
		]

	def get_work_order_consumption(self, work_order):
		if work_order not in self.work_order_consumption:
			self.work_order_consumption[work_order] = self.get_shared_consumption(work_order)

		return self.work_order_consumption[work_order]

	def get_shared_consumption(self, work_order):
		"""Materials of the work order's consumption entries, each shared by every finished good made since its
		run of consumptions: a consumption entry consumes for the finished goods still to be made."""
		stock_entry = frappe.qb.DocType("Stock Entry")
		materials = self.get_material_rows(
			(stock_entry.purpose == CONSUMPTION) & (stock_entry.work_order == work_order)
		)
		if not materials:
			return []

		goods = self.get_work_order_finished_goods(work_order)
		made = get_made_qty(goods)
		operations = self.get_job_card_operations({row.job_card for row in materials if row.job_card})
		starts = get_consumption_run_starts({row.entry_datetime for row in materials}, made)
		produced = {
			since: sum(qty for made_on, qty in made.items() if made_on >= since)
			for since in set(starts.values())
		}
		shared_fields = {
			since: get_shared_fields([good for good in goods if good.posting_datetime >= since])
			for since in produced
		}

		# Count an entry once per operation and required item, even if it used several batches or alternatives.
		covered = defaultdict(dict)
		for row in materials:
			row.run = (
				starts[row.entry_datetime],
				operations.get(row.job_card),
				get_required_item(row),
			)
			covered[row.run][row.reference_name] = flt(row.fg_completed_qty)

		covered_qty = {run: sum(entries.values()) for run, entries in covered.items()}
		order = frappe.get_lazy_doc("Work Order", work_order)
		still_to_make = max(order.target_qty - flt(order.produced_qty) - flt(order.process_loss_qty), 0)
		precision = frappe.get_precision("Serial and Batch Entry", "qty")
		for material in materials:
			run_qty = produced[starts[material.entry_datetime]]
			# entries of several stages can cover the same goods, so no more than are still to be made
			material.fg_completed_qty = max(min(covered_qty[material.run], run_qty + still_to_make), run_qty)
			material.is_left_over = flt(material.fg_completed_qty, precision) > flt(run_qty, precision)
			material.shared_fields = shared_fields[starts[material.entry_datetime]]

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
				stock_entry_detail.original_item,
				stock_entry_detail.name,
				stock_entry_detail.item_name,
				stock_entry_detail.parenttype.as_("reference_doctype"),
				stock_entry.name.as_("reference_name"),
				stock_entry.purpose,
				stock_entry.source_stock_entry,
				stock_entry_detail.is_finished_item,
				stock_entry_detail.transfer_qty.as_("row_qty"),
				stock_entry.fg_completed_qty,
				stock_entry.job_card,
				CombineDatetime(stock_entry.posting_date, stock_entry.posting_time).as_("entry_datetime"),
				sabb_entry.batch_no,
				sabb_entry.serial_no,
				sabb_entry.qty.as_("quantity"),
				sabb_entry.fg_serial_no,
				sabb_entry.fg_batch_no,
				sabb_entry.posting_datetime,
				get_ledger_creation(sabb_entry.parent).as_("ledger_creation"),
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

	def set_forward_data(self, value, sabb_data, value_field=None, after=None):
		path_key = (value_field, value)
		# the level above that follows it already lists every later movement, also of a part given back
		if path_key in self.forward_trace_path:
			return

		self.forward_trace_path.add(path_key)
		try:
			rows = self.get_visible_rows(self.get_sabb_entries(value, value_field=value_field, after=after))
			stock_entries = self.get_stock_entries(rows)
			self.load_receipts(rows)
			untargeted_rows = self.get_untargeted_transfer_rows(rows, stock_entries)
			reconciled_qty = self.get_reconciled_qty(value, rows, value_field)
			self.load_consumption_work_orders(stock_entries.values())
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
				if self.has_consumption.get(ste.work_order) and (goods := self.get_consuming_goods(row, ste)):
					self.add_finished_goods(row, sabb_data, goods, ste)
				elif ste.purpose in ("Manufacture", "Repack"):
					self.process_manufacture_or_repack_entry(row, sabb_data, ste)
				elif ste.purpose == "Disassemble" and self.is_taken_apart(row):
					if not self.is_made_by_another_entry(after, ste):
						self.add_disassembled_parts(row, sabb_data)
				elif ste.purpose not in TRANSFER_PURPOSES or row.voucher_detail_no in untargeted_rows:
					# issued, sent to a customer, a secondary item given up by a Disassemble or moved to no warehouse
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
				"Stock Entry",
				filters={"name": ("in", list(names))},
				fields=["name", "purpose", "work_order", "source_stock_entry"],
			)
		}

	def get_untargeted_transfer_rows(self, rows, stock_entries):
		"""Transfer rows without a target warehouse: the stock leaves like an issue."""
		detail_names = [
			row.voucher_detail_no
			for row in rows
			if row.reference_doctype == "Stock Entry"
			and stock_entries[row.reference_name].purpose in TRANSFER_PURPOSES
		]
		if not detail_names:
			return set()

		return set(
			frappe.get_all(
				"Stock Entry Detail",
				filters={"name": ("in", detail_names), "t_warehouse": ("is", "not set")},
				pluck="name",
			)
		)

	def load_consumption_work_orders(self, stock_entries):
		"""Load once per work order whether it has consumption entries."""
		work_orders = {
			d.work_order for d in stock_entries if d.work_order and d.purpose in ("Manufacture", CONSUMPTION)
		} - self.has_consumption.keys()
		if not work_orders:
			return

		consumed = frappe.get_all(
			"Stock Entry",
			filters={"work_order": ("in", list(work_orders)), "purpose": CONSUMPTION, "docstatus": 1},
			pluck="work_order",
			distinct=True,
		)
		self.has_consumption.update({work_order: work_order in consumed for work_order in work_orders})

	def get_consuming_goods(self, row, ste):
		"""Finished goods of the work order the outward row went into: a consumption entry consumes for every
		good still to be made, a Manufacture for its own goods that no material is mapped to."""
		if ste.purpose not in ("Manufacture", CONSUMPTION) or row.fg_serial_no or row.fg_batch_no:
			return []

		goods = self.get_work_order_finished_goods(ste.work_order)
		if ste.purpose == CONSUMPTION:
			return [good for good in goods if good.posting_datetime >= row.posting_datetime]

		mapped = {
			entry.serial_no or entry.batch_no
			for entry in self.get_mapped_fg_entries(row.reference_name, row.item_code)
		}
		return [
			good
			for good in goods
			if good.reference_name == row.reference_name and (good.serial_no or good.batch_no) not in mapped
		]

	def add_finished_goods(self, row, batch_details, goods, ste):
		"""Link an outward serial / batch to each finished good, and trace the goods forward."""
		new_goods, keys = {}, set()
		for good in goods:
			key = (good.item_code, good.reference_name, good.serial_no or good.batch_no)
			keys.add(key)
			if key in new_goods:
				# a finished good split over several rows
				new_goods[key].qty += good.qty
				if new_goods[key].warehouse != good.warehouse:
					new_goods[key].warehouse = None
			elif key not in batch_details:
				new_goods[key] = frappe._dict(good, raw_materials=frappe._dict())

		batch_details.update(new_goods)
		# which finished good got which of several consumed serial / batch nos is not recorded
		shared = self.get_shared_manufactures(row, ste.work_order, goods) if len(keys) > 1 else ()
		for key in keys:
			if batch_details[key].reference_name in shared:
				batch_details[key].is_estimated = 1
			self.add_direct_outward_entry(frappe._dict(row), batch_details[key].raw_materials)

		for good in new_goods.values():
			if value := good.serial_no or good.batch_no:
				self.set_forward_data(
					value, good.raw_materials, "serial_no" if good.serial_no else "batch_no", after=good
				)

	def get_shared_manufactures(self, row, work_order, goods):
		"""Manufacture entries that several serial / batch nos of the row's material may have gone into."""
		inputs = self.get_work_order_inputs(work_order)
		vouchers = {(good.posting_datetime, True, good.reference_name): () for good in goods}
		for voucher, materials in inputs[self.required_items[row.voucher_detail_no]].items():
			_, is_manufacture, _ = voucher
			if not is_manufacture or voucher in vouchers:
				vouchers[voucher] = materials

		targets = {None, *(good.serial_no or good.batch_no for good in goods)}
		# a consumption entry consumes for every Manufacture posted at or after it
		consumed, shared = set(), set()
		for voucher in sorted(vouchers):
			_, is_manufacture, name = voucher
			used = set(consumed) if is_manufacture else consumed
			for value, target in vouchers[voucher]:
				if len(used) > 1:
					break
				if target in targets:
					used.add(value)

			if is_manufacture and len(used) > 1:
				shared.add(name)

		return shared

	def get_work_order_inputs(self, work_order):
		"""Materials of the consumption and Manufacture entries of a work order, each with the finished good it
		is mapped to: {required item: {(posting datetime, is Manufacture, voucher): materials}}"""
		if work_order not in self.work_order_inputs:
			stock_entry = frappe.qb.DocType("Stock Entry")
			materials = self.get_material_rows(
				stock_entry.purpose.isin(["Manufacture", CONSUMPTION])
				& (stock_entry.work_order == work_order)
			)
			inputs = defaultdict(lambda: defaultdict(set))
			for material in materials:
				required_item = self.required_items[material.name] = get_required_item(material)
				voucher = (material.entry_datetime, material.purpose != CONSUMPTION, material.reference_name)
				value = (material.item_code, material.serial_no, material.batch_no)
				target = material.fg_serial_no or material.fg_batch_no or None
				inputs[required_item][voucher].add((value, target))

			self.work_order_inputs[work_order] = inputs

		return self.work_order_inputs[work_order]

	def get_work_order_finished_goods(self, work_order):
		if work_order not in self.finished_goods:
			self.finished_goods[work_order] = self.get_finished_good_rows(work_order)

		return self.finished_goods[work_order]

	def get_finished_good_rows(self, work_order):
		stock_entry = frappe.qb.DocType("Stock Entry")
		stock_entry_detail = frappe.qb.DocType("Stock Entry Detail")
		sabe = frappe.qb.DocType("Serial and Batch Entry")
		posting_datetime = CombineDatetime(stock_entry.posting_date, stock_entry.posting_time)
		production_item = frappe.db.get_value("Work Order", work_order, "production_item")

		query = (
			frappe.qb.from_(stock_entry)
			.inner_join(stock_entry_detail)
			.on(stock_entry.name == stock_entry_detail.parent)
			.left_join(sabe)
			.on((sabe.parent == stock_entry_detail.serial_and_batch_bundle) & (sabe.docstatus == 1))
			.select(
				stock_entry_detail.item_code,
				stock_entry_detail.item_name,
				sabe.serial_no,
				sabe.batch_no,
				Coalesce(sabe.qty, stock_entry_detail.transfer_qty).as_("qty"),
				stock_entry_detail.parenttype.as_("reference_doctype"),
				stock_entry_detail.parent.as_("reference_name"),
				stock_entry_detail.t_warehouse.as_("warehouse"),
				posting_datetime.as_("posting_datetime"),
				get_ledger_creation(sabe.parent).as_("ledger_creation"),
				stock_entry.process_loss_qty,
			)
			.where(
				(stock_entry.docstatus == 1)
				& (stock_entry.purpose == "Manufacture")
				& (stock_entry.work_order == work_order)
				& (stock_entry_detail.is_finished_item == 1)
				& (stock_entry_detail.item_code == production_item)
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
			goods = [good for good in goods if good.main_row or is_mapped_to(row, good)]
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
		goods = [good for good in self.get_voucher_materials(row) if good.is_finished_item]
		if count_values(goods) > 1:
			# which of several finished goods gave which of several parts of an item is not recorded, unless mapped
			item_parts = defaultdict(set)
			for part in all_parts:
				item_parts[part.item_code].add((part.serial_no or part.batch_no, get_fg_key(part)))
			for part in parts:
				part.is_estimated = not is_mapped(part) and len(item_parts[part.item_code]) > 1

		self.add_goods(row, batch_details, parts)

	def add_goods(self, row, batch_details, goods):
		"""Link an outward serial / batch to the goods it went into, and trace each good forward."""
		if not goods:
			self.add_direct_outward_entry(row, batch_details)
			return

		new_goods, keys = [], set()
		for good in goods:
			key = (
				good.item_code,
				good.reference_doctype,
				good.reference_name,
				good.serial_no or good.batch_no,
			)
			if key not in batch_details:
				good.update(
					{
						"posting_datetime": row.posting_datetime,
						"indent": 0,
						"raw_materials": frappe._dict(),
						"entries": set(),
					}
				)
				batch_details[key] = good
				new_goods.append(good)

			if good.get("is_estimated"):
				batch_details[key].is_estimated = 1
			add_good_part(batch_details[key], good)
			keys.add(key)

		# once per good, however many of its parts the receipt row brought in
		for key in keys:
			self.add_direct_outward_entry(frappe._dict(row), batch_details[key].raw_materials)

		for good in new_goods:
			if value := good.serial_no or good.batch_no:
				# the serial / batch no may have gone out before this voucher brought it in
				self.set_forward_data(
					value, good.raw_materials, "serial_no" if good.serial_no else "batch_no", after=good
				)

	def get_supplied_entries(self, row, receipt_row):
		return self.supplied_entries[(receipt_row, row.item_code)]

	def load_receipts(self, rows):
		"""Load supplied bundles and their outputs once per receipt."""
		receipts = {
			row.reference_name for row in rows if row.reference_doctype == "Subcontracting Receipt"
		} - self.loaded_receipts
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
				item.parenttype.as_("reference_doctype"),
				item.parent.as_("reference_name"),
				# untracked goods accepted and rejected in one row are in two warehouses
				Coalesce(
					sabe.warehouse,
					Case()
					.when(item.rejected_qty == 0, item.warehouse)
					.when(item.qty == 0, item.rejected_warehouse),
				).as_("warehouse"),
				sabe.serial_no,
				sabe.batch_no,
				Coalesce(sabe.qty, (item.qty + item.rejected_qty) * Coalesce(item.conversion_factor, 1)).as_(
					"qty"
				),
				Coalesce(sabe.name, item.name).as_("entry"),
				get_ledger_creation(sabe.parent).as_("ledger_creation"),
			)
			.where(item.parent.isin(list(receipts)))
		).run(as_dict=True)

		for good in goods:
			self.receipt_goods[good.main_row or good.name].append(good)

	def is_made_by_another_entry(self, good, disassembly):
		"""Whether the traced good was made by another entry than the one the Disassemble was made against."""
		if not good or not disassembly.source_stock_entry:
			return False

		if good.reference_name in self.disassembled_parts:
			# a Disassemble can only have given back goods that were made before it
			maker = frappe.db.get_value(
				"Stock Ledger Entry",
				{
					"voucher_type": "Stock Entry",
					"voucher_no": disassembly.source_stock_entry,
					"is_cancelled": 0,
				},
				["posting_datetime", "creation as ledger_creation"],
				as_dict=True,
			)
			return not is_posted_before(maker, good)

		return good.reference_name != disassembly.source_stock_entry

	def is_taken_apart(self, row):
		"""Whether the outward row is a finished good its Disassemble entry took apart."""
		return any(
			material.is_finished_item and material.name == row.voucher_detail_no
			for material in self.get_voucher_materials(row)
		)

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

	def get_reconciled_qty(self, value, rows, value_field=None):
		"""Net qty change of the serial / batch no by each Stock Reconciliation in rows, by voucher, warehouse and serial no."""
		if not any(row.reference_doctype == "Stock Reconciliation" for row in rows):
			return {}

		reconciled_qty = defaultdict(float)
		for row in [*rows, *self.get_sabb_entries(value, "Inward", value_field)]:
			if row.reference_doctype == "Stock Reconciliation":
				reconciled_qty[(row.reference_name, row.warehouse, row.serial_no)] += flt(row.qty)

		return reconciled_qty

	def add_written_off_entry(self, row, batch_details, reconciled_qty):
		"""A Stock Reconciliation takes out the whole serial / batch and puts back its new qty: show what it wrote off."""
		net_qty = reconciled_qty.pop((row.reference_name, row.warehouse, row.serial_no), 0)
		net_qty = flt(net_qty, frappe.get_precision("Serial and Batch Entry", "qty"))
		if net_qty < 0:
			self.add_direct_outward_entry(frappe._dict(row, qty=net_qty), batch_details)

	def add_direct_outward_entry(self, row, batch_details):
		key = (
			row.item_code,
			row.reference_doctype,
			row.reference_name,
			row.warehouse,
			row.serial_no,
			row.batch_no,
		)
		if key in batch_details:
			batch_details[key].qty += row.qty
		else:
			row["indent"] = 0
			batch_details[key] = row

	def get_sabb_entries(self, value, type_of_transaction=None, value_field=None, after=None):
		"""Entries of a serial no or batch. A serial no and a batch can share a name: value_field tells which."""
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
				SABB.voucher_detail_no,
				SABE.batch_no,
				SABE.serial_no,
				SABE.qty,
				SABB.item_code,
				SABB.item_name,
				SABB.posting_datetime,
				SABB.warehouse,
				SABE.fg_serial_no,
				SABE.fg_batch_no,
				get_ledger_creation(SABB.name).as_("ledger_creation"),
			)
			.where(
				(SABB.is_cancelled == 0)
				& (SABE.docstatus == 1)
				& (SABB.type_of_transaction == type_of_transaction)
				& ExistsCriterion(posted)
			)
			.orderby(SABB.posting_datetime)
			.orderby(Field("ledger_creation"))
		)

		if value_field:
			query = query.where(SABE[value_field] == value)
		else:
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

			key = (fg_item.item_code, row.reference_name, fg_value)

			if key not in batch_details:
				serial_no, batch_no = self.get_serial_batch_no(fg_item.serial_and_batch_bundle)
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
					self.set_forward_data(
						serial_no or batch_no,
						fg_item.raw_materials,
						"serial_no" if serial_no else "batch_no",
						after=fg_item,
					)
			else:
				batch_details[key].raw_materials[
					(row.item_code, row.reference_name, row.serial_no, row.batch_no)
				] = row

	def get_finished_item_from_stock_entry(self, reference_name, detail_name=None):
		filters = {"parent": reference_name, "is_finished_item": 1}
		if detail_name:
			filters["name"] = detail_name

		stock_entry_detail = frappe.qb.DocType("Stock Entry Detail")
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
				get_ledger_creation(stock_entry_detail.serial_and_batch_bundle).as_("ledger_creation"),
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

			mapped_entries = [
				entry
				for entry in self.get_finished_outputs(stock_entry)
				if (entry.serial_no in serial_nos if entry.serial_no else entry.batch_no in batch_nos)
			]

		self.mapped_fg_entries[(stock_entry, item_code)] = mapped_entries
		return mapped_entries

	def get_serial_batch_no(self, serial_and_batch_bundle):
		sabb_details = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": serial_and_batch_bundle},
			fields=["batch_no", "serial_no"],
		)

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


def get_shared_fields(goods):
	"""Which of the serial no and the batch no differ between the goods, or are made by several vouchers: a
	trace by it gives each voucher and value only a share of the materials."""
	return {
		field
		for field in ("serial_no", "batch_no")
		if len({(good.reference_name, good[field]) for good in goods}) > 1
	}


def get_made_qty(goods):
	"""Qty made at each posting datetime, process loss included."""
	made, entries = defaultdict(float), set()
	for good in goods:
		made[good.posting_datetime] += flt(good.qty)
		# a good comes once for each serial / batch no, the loss once for each entry
		if good.reference_name not in entries:
			entries.add(good.reference_name)
			made[good.posting_datetime] += flt(good.process_loss_qty)

	return made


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
	"""Goods of an item that came in more than one serial / batch no. Receipt rows of the same item, such as a
	finished good and its scrap, don't share: every material went into each of them."""
	values = defaultdict(set)
	for good in goods:
		if good.serial_no or good.batch_no:
			values[(good.item_code, good.name)].add(good.serial_no or good.batch_no)

	return [good for good in goods if len(values[(good.item_code, good.name)]) > 1]


def count_values(rows):
	"""Number of different serial / batch nos in rows; an untracked item counts as one."""
	return len({(row.item_code, row.serial_no, row.batch_no) for row in rows})


def get_required_item(material):
	"""Item of the BOM the material is, or stands in for as an alternative."""
	return material.original_item or material.item_code


def get_mapped_disassembled_goods(sabb_data, goods, parts, value_parts):
	"""Finished goods the traced part is mapped to, each shared by the qty of the parts of the item it gave back."""
	fg_qty = defaultdict(float)
	for good in goods:
		fg_qty[get_good_key(good)] += abs(flt(good.quantity or good.row_qty))

	given_qty, value_qty = get_given_qty(fg_qty, parts), get_qty_by_finished_good(value_parts)
	total_qty = sum(value_qty.values())
	is_partly_mapped = not all(is_mapped(part) for part in parts)
	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	# which finished good a part of a batch split between them came from is not recorded
	is_part = len(value_qty) > 1 and flt(sabb_data.qty, precision) != flt(total_qty, precision)

	goods = [good for good in goods if get_good_key(good) in value_qty]
	for good in goods:
		key = get_good_key(good)
		share = flt(sabb_data.qty) * value_qty[key] / total_qty / given_qty[key]
		good.qty = abs(flt(good.quantity)) * share
		good.is_estimated = is_part or (is_partly_mapped and len(fg_qty) > 1)

	return goods


def get_given_qty(fg_qty, parts):
	"""Qty of the parts each finished good gave back: the ones mapped to it, and the ones mapped to none, shared by
	the finished goods with fewer mapped parts than their qty accounts for."""
	given_qty = get_qty_by_finished_good(parts)
	unmapped_qty = given_qty.pop(UNMAPPED, 0)
	if not unmapped_qty:
		return given_qty

	parts_per_unit = (unmapped_qty + sum(given_qty.values())) / sum(fg_qty.values())
	missing_qty = {key: max(parts_per_unit * qty - given_qty[key], 0) for key, qty in fg_qty.items()}
	total_missing_qty = sum(missing_qty.values())
	for key, qty in missing_qty.items():
		given_qty[key] += unmapped_qty * qty / total_missing_qty

	return given_qty


def get_qty_by_finished_good(parts):
	"""Qty of the parts mapped to each finished good serial / batch no, and to none."""
	qty = defaultdict(float)
	for part in parts:
		qty[get_fg_key(part)] += abs(flt(part.qty))

	return qty


def get_fg_key(material):
	"""Key of the finished good the material is mapped to, UNMAPPED without one."""
	return get_good_key(frappe._dict(serial_no=material.fg_serial_no, batch_no=material.fg_batch_no))


def get_good_key(good):
	"""Serial no of the good, or its batch no when it has none, kept apart as they can share a name."""
	return good.serial_no or None, None if good.serial_no else good.batch_no or None


def is_mapped(material):
	return bool(material.fg_serial_no or material.fg_batch_no)


def is_mapped_to(material, good):
	"""Whether the material is mapped to the good: by its serial no, or by its batch no when it has none."""
	if material.fg_serial_no:
		return material.fg_serial_no == good.serial_no
	return not good.serial_no and material.fg_batch_no == good.batch_no


def get_consumption_run_starts(consumed_on, made_on):
	"""First consumption of each consumption's run: consumptions with no Manufacture between them cover the
	same finished goods still to be made."""
	starts, start, previous = {}, None, None
	for entry_datetime in sorted(consumed_on):
		if start is None or any(previous <= made < entry_datetime for made in made_on):
			start = entry_datetime
		starts[entry_datetime], previous = start, entry_datetime

	return starts


def get_material_qty(material, fg_qty, mapped_fg_qty=0):
	if material.fg_serial_no:
		# the finished good is one unit, or the share of it that is traced
		return abs(flt(material.quantity)) * (flt(fg_qty) or 1)

	if material.fg_batch_no:
		ratio = flt(fg_qty) / mapped_fg_qty if fg_qty and mapped_fg_qty else 1.0
	else:
		ratio = flt(fg_qty) / (flt(material.fg_completed_qty) or flt(fg_qty)) if fg_qty else 1.0

	# never more than was consumed
	ratio = min(ratio, 1)
	if material.serial_no or material.batch_no:
		return abs(flt(material.quantity)) * ratio

	return flt(material.row_qty) * ratio


def is_guessed_share(material, good):
	"""Whether the serial no is shared with other units of the good: which one it went into is not known."""
	# a Disassemble records what it took apart
	if not material.serial_no or material.purpose == "Disassemble":
		return False

	precision = frappe.get_precision("Serial and Batch Entry", "qty")
	# a serialized good is one unit, or the share of it that is traced
	good_qty = (flt(good.qty) or 1) if good.serial_no else 1
	return flt(material.qty, precision) < flt(abs(flt(material.quantity)) * good_qty, precision)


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
