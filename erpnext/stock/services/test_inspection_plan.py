# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import nowdate

from erpnext.controllers.stock_controller import check_item_quality_inspection
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import (
	make_item_group,
	make_quality_trigger,
)
from erpnext.stock.services.inspection_plan import make_inspection_plan
from erpnext.stock.services.quality_enforcement import enforce_inspection_points
from erpnext.stock.services.quality_events import INBOUND, OUTBOUND, movements_of
from erpnext.stock.services.test_quality_warehouse import make_warehouse
from erpnext.tests.utils import ERPNextTestSuite

REAL_WH = "_Test Warehouse - _TC"
OTHER_WH = "_Test Warehouse 1 - _TC"


def make_test_item(item_group=None):
	return make_item(
		item_code=f"_Test QC Resolution Item {frappe.generate_hash(length=8)}",
		properties={"is_stock_item": 1, "item_group": item_group} if item_group else {"is_stock_item": 1},
	)


def pr_doc(item_code, warehouse=REAL_WH, qty=5, supplier=None, is_internal_supplier=0):
	# lightweight stand-in for a Purchase Receipt; resolution reads item rows and
	# warehouses, not a persisted document
	return frappe._dict(
		doctype="Purchase Receipt",
		flags=frappe._dict(),
		supplier=supplier,
		is_internal_supplier=is_internal_supplier,
		items=[frappe._dict(item_code=item_code, warehouse=warehouse, qty=qty, stock_qty=qty)],
	)


def dn_doc(item_code, quality_inspection=None, docstatus=1, customer=None, is_return=0):
	# lightweight stand-in for a submitting Delivery Note
	return frappe._dict(
		doctype="Delivery Note",
		flags=frappe._dict(),
		docstatus=docstatus,
		customer=customer,
		is_return=is_return,
		items=[
			frappe._dict(
				item_code=item_code,
				warehouse=REAL_WH,
				qty=-1 if is_return else 1,
				idx=1,
				quality_inspection=quality_inspection,
			)
		],
	)


def se_doc(item_code, s_warehouse, t_warehouse):
	return frappe._dict(
		doctype="Stock Entry",
		flags=frappe._dict(),
		stock_entry_type="Material Transfer",
		items=[
			frappe._dict(
				item_code=item_code,
				s_warehouse=s_warehouse,
				t_warehouse=t_warehouse,
				qty=5,
				stock_qty=5,
				idx=1,
			)
		],
	)


def plan_points(doc):
	return make_inspection_plan(doc).points


def enforce(doc):
	enforce_inspection_points(doc, make_inspection_plan(doc))


def make_qi_template():
	name = f"_Test QC Trigger Template {frappe.generate_hash(length=8)}"
	parameter = f"_Test QC Trigger Parameter {frappe.generate_hash(length=8)}"
	frappe.get_doc(
		{"doctype": "Quality Inspection Parameter", "parameter": parameter, "description": parameter}
	).insert(ignore_permissions=True)
	frappe.get_doc(
		{
			"doctype": "Quality Inspection Template",
			"quality_inspection_template_name": name,
			"item_quality_inspection_parameter": [{"specification": parameter, "value": "OK"}],
		}
	).insert(ignore_permissions=True)
	return name


class TestInspectionPlan(ERPNextTestSuite):
	def test_movements_decomposition_and_update_stock_gating(self):
		# a Stock Entry transfer exposes both directions
		se = frappe._dict(
			doctype="Stock Entry",
			items=[frappe._dict(item_code="X", s_warehouse="A", t_warehouse="B", qty=1)],
		)
		self.assertEqual({direction for _r, direction, _w in movements_of(se)}, {INBOUND, OUTBOUND})

		# a Sales Invoice only moves stock when update_stock is set
		si = frappe._dict(
			doctype="Sales Invoice",
			update_stock=0,
			items=[frappe._dict(item_code="X", warehouse="A", qty=1)],
		)
		self.assertEqual(list(movements_of(si)), [])
		si.update_stock = 1
		self.assertEqual(next(movements_of(si))[1], OUTBOUND)

	def test_returns_reverse_the_movement_direction(self):
		# a customer return on a Delivery Note brings stock back in
		dn_return = frappe._dict(
			doctype="Delivery Note",
			is_return=1,
			items=[frappe._dict(item_code="X", warehouse=REAL_WH, qty=-1)],
		)
		self.assertEqual(next(movements_of(dn_return))[1], INBOUND)

		# a purchase return sends stock back out
		pr_return = frappe._dict(
			doctype="Purchase Receipt",
			is_return=1,
			items=[frappe._dict(item_code="X", warehouse=REAL_WH, qty=-1)],
		)
		self.assertEqual(next(movements_of(pr_return))[1], OUTBOUND)

	def test_inbound_trigger_matches_delivery_note_return(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Delivery Note", "direction": "Inbound", "action": "Block"}],
		)

		# the return (inbound) matches…
		self.assertEqual(len(plan_points(dn_doc(item.name, is_return=1))), 1)

		# …while the normal delivery (outbound) does not
		self.assertEqual(plan_points(dn_doc(item.name, docstatus=0)), [])

	def test_transit_warehouse_legs_are_skipped(self):
		transit = make_warehouse("_Test Transit WH", warehouse_type="Transit")

		# first transit entry (real source -> transit): only the source-out leg counts
		first = frappe._dict(
			doctype="Stock Entry",
			items=[frappe._dict(item_code="X", s_warehouse=REAL_WH, t_warehouse=transit)],
		)
		self.assertEqual(
			[(direction, wh) for _r, direction, wh in movements_of(first)], [(OUTBOUND, REAL_WH)]
		)

		# end transit entry (transit -> real target): only the target-in leg counts
		end = frappe._dict(
			doctype="Stock Entry",
			items=[frappe._dict(item_code="X", s_warehouse=transit, t_warehouse=REAL_WH)],
		)
		self.assertEqual([(direction, wh) for _r, direction, wh in movements_of(end)], [(INBOUND, REAL_WH)])

	def test_resolves_item_level_trigger(self):
		item = make_test_item()
		(trigger,) = make_quality_trigger(item_code=item.name)  # Purchase Receipt / Inbound

		points = plan_points(pr_doc(item.name))
		self.assertEqual(len(points), 1)
		point = points[0]
		self.assertEqual(point.rule.name, trigger.name)
		self.assertEqual(
			point.rule_fields(),
			{
				"quality_rule_source_type": "Item",
				"quality_rule_source": item.name,
				"quality_rule": "Purchase Receipt · Inbound · Quarantine",
			},
		)
		self.assertEqual(point.action, "Quarantine")
		self.assertEqual(point.direction, INBOUND)
		self.assertEqual(point.inspection_basis, "Sample")

	def test_no_trigger_yields_no_points(self):
		item = make_test_item()
		self.assertEqual(plan_points(pr_doc(item.name)), [])

	def test_item_group_inheritance(self):
		group = make_item_group()
		make_quality_trigger(item_group=group)
		item = make_test_item(item_group=group)

		self.assertEqual(len(plan_points(pr_doc(item.name))), 1)

	def test_item_level_overrides_item_group(self):
		group = make_item_group()
		make_quality_trigger(item_group=group)
		item = make_test_item(item_group=group)
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Purchase Receipt", "action": "Warn"}],
		)

		points = plan_points(pr_doc(item.name))
		self.assertEqual(len(points), 1)
		self.assertEqual(points[0].action, "Warn")  # most-specific (item) wins

	def test_nearest_group_beats_ancestor(self):
		root = make_item_group(is_group=1)
		leaf = make_item_group(parent=root)
		item = make_test_item(item_group=leaf)

		make_quality_trigger(
			item_group=root,
			events=[{"document_type": "Purchase Receipt", "action": "Warn"}],
		)
		make_quality_trigger(
			item_group=leaf,
			events=[{"document_type": "Purchase Receipt", "action": "Block"}],
		)

		points = plan_points(pr_doc(item.name))
		self.assertEqual(len(points), 1)
		self.assertEqual(points[0].action, "Block")

	def test_condition_trigger_is_checked_before_a_plain_one(self):
		group = make_item_group()
		item = make_test_item(item_group=group)

		make_quality_trigger(
			item_group=group,
			events=[{"document_type": "Purchase Receipt", "action": "Warn"}],
			condition="row.qty > 100",
		)
		make_quality_trigger(item_group=group)

		self.assertEqual(plan_points(pr_doc(item.name, qty=5))[0].action, "Quarantine")
		self.assertEqual(plan_points(pr_doc(item.name, qty=200))[0].action, "Warn")

	def test_template_comes_from_the_trigger(self):
		template = make_qi_template()
		item = make_test_item()
		make_quality_trigger(item_code=item.name, inspection_template=template)

		points = plan_points(pr_doc(item.name))
		self.assertEqual(points[0].inspection_template, template)

	def test_supplier_scoped_trigger_matches_only_that_supplier(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name, supplier="_Test Supplier")

		# a receipt from another supplier is not this trigger's business
		self.assertEqual(plan_points(pr_doc(item.name, supplier="_Test Supplier 1")), [])
		self.assertEqual(len(plan_points(pr_doc(item.name, supplier="_Test Supplier"))), 1)

	def test_supplier_filter_is_ignored_on_a_selling_event(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name,
			supplier="_Test Supplier",
			events=[
				{"document_type": "Purchase Receipt"},
				{"document_type": "Delivery Note", "direction": "Outbound", "action": "Block"},
			],
		)

		# the delivery carries no supplier; the buying filter must not decide it
		points = plan_points(dn_doc(item.name, customer="_Test Customer"))
		self.assertEqual([point.action for point in points], ["Block"])

	def test_customer_scoped_trigger_matches_only_that_customer(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name,
			customer="_Test Customer",
			events=[{"document_type": "Delivery Note", "direction": "Outbound", "action": "Block"}],
		)

		# a delivery to another customer is not this trigger's business
		self.assertEqual(plan_points(dn_doc(item.name, customer="_Test Customer 1")), [])
		self.assertEqual(len(plan_points(dn_doc(item.name, customer="_Test Customer"))), 1)

	def test_warehouse_list_matches_each_listed_warehouse_only(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name, warehouse=[REAL_WH, OTHER_WH])

		for warehouse in (REAL_WH, OTHER_WH):
			with self.subTest(warehouse=warehouse):
				self.assertEqual(len(plan_points(pr_doc(item.name, warehouse=warehouse))), 1)
		self.assertEqual(plan_points(pr_doc(item.name, warehouse="_Test Warehouse 2 - _TC")), [])

	def test_supplier_list_matches_each_listed_supplier_only(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name, supplier=["_Test Supplier", "_Test Supplier 1"])

		for supplier in ("_Test Supplier", "_Test Supplier 1"):
			with self.subTest(supplier=supplier):
				self.assertEqual(len(plan_points(pr_doc(item.name, supplier=supplier))), 1)
		self.assertEqual(plan_points(pr_doc(item.name, supplier="_Test Supplier 2")), [])

	def test_customer_list_matches_each_listed_customer_only(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name,
			customer=["_Test Customer", "_Test Customer 1"],
			events=[{"document_type": "Delivery Note", "direction": "Outbound", "action": "Block"}],
		)

		for customer in ("_Test Customer", "_Test Customer 1"):
			with self.subTest(customer=customer):
				self.assertEqual(len(plan_points(dn_doc(item.name, customer=customer))), 1)
		self.assertEqual(plan_points(dn_doc(item.name, customer="_Test Customer 2")), [])

	def test_warehouse_filter_checks_each_leg_of_a_transfer(self):
		item = make_test_item()
		# target on the inbound leg, source on the outbound leg
		make_quality_trigger(
			item_code=item.name,
			warehouse=OTHER_WH,
			events=[
				{
					"document_type": "Stock Entry",
					"stock_entry_type": "Material Transfer",
					"direction": "Inbound",
				}
			],
		)
		make_quality_trigger(
			item_code=item.name,
			warehouse=REAL_WH,
			events=[
				{
					"document_type": "Stock Entry",
					"stock_entry_type": "Material Transfer",
					"direction": "Outbound",
				}
			],
		)

		points = plan_points(se_doc(item.name, REAL_WH, OTHER_WH))
		self.assertEqual(
			{(point.direction, point.warehouse) for point in points},
			{(INBOUND, OTHER_WH), (OUTBOUND, REAL_WH)},
		)

	def test_row_inspection_answers_the_block_point_not_the_quarantine(self):
		item = make_test_item()
		events = [
			{
				"document_type": "Stock Entry",
				"stock_entry_type": "Material Transfer",
				"direction": "Inbound",
				"action": "Quarantine",
			},
			{
				"document_type": "Stock Entry",
				"stock_entry_type": "Material Transfer",
				"direction": "Outbound",
				"action": "Block",
			},
		]
		make_quality_trigger(item_code=item.name, events=events)

		doc = se_doc(item.name, REAL_WH, OTHER_WH)
		doc.get("items")[0].name = "row-1"
		plan = make_inspection_plan(doc)

		# quarantined stock is inspected on its lot, so the row's inspection is the Block one
		self.assertEqual(plan.point_for("row-1").action, "Block")
		self.assertEqual(plan.inbound_point("row-1").action, "Quarantine")

	def test_header_warehouse_filters_movements(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name, warehouse=REAL_WH)

		# movement into a different warehouse does not match
		self.assertEqual(plan_points(pr_doc(item.name, warehouse="_Other - _TC")), [])
		# movement into the applicable warehouse matches
		self.assertEqual(len(plan_points(pr_doc(item.name, warehouse=REAL_WH))), 1)

	def test_internal_transfer_filter_matches_only_internal_documents(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name, transfer_type="Internal Transfer")

		self.assertEqual(plan_points(pr_doc(item.name)), [])
		self.assertEqual(len(plan_points(pr_doc(item.name, is_internal_supplier=1))), 1)


def make_submitted_inspection(item_code):
	qi = frappe.get_doc(
		{
			"doctype": "Quality Inspection",
			"inspection_type": "Outgoing",
			"reference_type": "Delivery Note",
			"reference_name": "_Test QC Reference",
			"item_code": item_code,
			"sample_size": 1,
			"report_date": nowdate(),
			"inspected_by": frappe.session.user,
			"manual_inspection": 1,
		}
	)
	qi.flags.ignore_links = True
	qi.insert(ignore_permissions=True, ignore_links=True)
	qi.submit()
	return qi.name


class TestInspectionEnforcement(ERPNextTestSuite):
	def _item_with_outbound_trigger(self, action):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Delivery Note", "direction": "Outbound", "action": action}],
		)
		return item.name

	def test_block_stops_submission_without_inspection(self):
		item = self._item_with_outbound_trigger("Block")
		self.assertRaises(frappe.ValidationError, enforce, dn_doc(item))

	def test_block_allows_submission_with_submitted_inspection(self):
		item = self._item_with_outbound_trigger("Block")
		qi = make_submitted_inspection(item)
		enforce(dn_doc(item, quality_inspection=qi))  # no exception

	def test_warn_does_not_block_submission(self):
		item = self._item_with_outbound_trigger("Warn")
		enforce(dn_doc(item))  # warns, but does not raise


class TestMakeInspectionButton(ERPNextTestSuite):
	def test_all_items_offered_with_required_marking(self):
		triggered = make_test_item()
		make_quality_trigger(item_code=triggered.name, events=[receipt_event("Block")])
		plain = make_test_item()
		entry = draft_receipt(triggered.name, plain.name)

		# every item is offered (ad-hoc inspection is allowed); the plan marks
		# which ones inspection is required for
		result = offer(entry)
		required = {item["item_code"]: item["inspection_required"] for item in result}
		self.assertEqual(required, {triggered.name: True, plain.name: False})

	def test_trigger_for_other_doctype_is_not_required(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name)  # Purchase Receipt only

		# offered on a Stock Entry for ad-hoc use, but not required there
		self.assertFalse(offer(draft_receipt(item.name))[0]["inspection_required"])

	def test_quarantine_row_is_inspected_on_its_lot(self):
		item = make_test_item()
		from erpnext.stock.services.test_quality_quarantine import make_qc_store, make_qc_warehouse

		make_quality_trigger(item_code=item.name, events=[receipt_event("Quarantine")])
		store = make_qc_store(make_qc_warehouse("_Test QC Dialog WH"))

		offered = offer(draft_receipt(item.name, warehouse=store))[0]
		self.assertFalse(offered["inspection_required"])
		self.assertTrue(offered["inspected_on_lot"])

	def test_stale_client_inspection_link_is_refreshed_from_the_database(self):
		item = make_test_item()
		make_quality_trigger(item_code=item.name, events=[receipt_event("Block")])
		entry = draft_receipt(item.name)

		# the browser still carries a link to an inspection cancelled meanwhile;
		# the database row has none, so the item must be offered again
		stale_row = {
			"item_code": item.name,
			"name": entry.items[0].name,
			"quality_inspection": "MAT-QA-STALE",
		}
		offered = check_item_quality_inspection("Stock Entry", 0, [stale_row], entry.name)
		self.assertEqual(len(offered), 1)
		self.assertFalse(offered[0]["quality_inspection"])

	def test_sample_size_computed_from_the_trigger(self):
		# 10% of the quantity, rounded up
		percent_item = make_test_item()
		make_quality_trigger(
			item_code=percent_item.name,
			sample_size=10,
			sample_size_is_percentage=1,
			events=[receipt_event("Block")],
		)
		self.assertEqual(offer(draft_receipt(percent_item.name, qty=55))[0]["sample_quantity"], 6)

		# a fixed sample is capped at the quantity on hand
		fixed_item = make_test_item()
		make_quality_trigger(item_code=fixed_item.name, sample_size=100, events=[receipt_event("Block")])
		self.assertEqual(offer(draft_receipt(fixed_item.name, qty=5))[0]["sample_quantity"], 5)

	def test_offered_negative_rows_use_physical_quantities(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name, sample_size=20, sample_size_is_percentage=1, events=[receipt_event("Block")]
		)
		entry = draft_receipt(item.name)

		# a return row carries -5; inspection thinks in physical units
		row = {"item_code": item.name, "name": entry.items[0].name, "qty": -5}
		offered = check_item_quality_inspection("Stock Entry", 0, [row], entry.name)
		self.assertEqual(offered[0]["qty"], 5)
		self.assertEqual(offered[0]["sample_quantity"], 1)  # ceil(20% of 5)

	def test_offered_items_carry_their_inspection_basis(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name, inspection_basis="Each Quantity", events=[receipt_event("Block")]
		)
		plain = make_test_item()

		offered = {row["item_code"]: row for row in offer(draft_receipt(item.name, plain.name))}
		self.assertEqual(offered[item.name]["inspection_basis"], "Each Quantity")
		# no point on the row falls back to a sample inspection
		self.assertEqual(offered[plain.name]["inspection_basis"], "Sample")

	def test_inspection_source_comes_from_the_rows_point(self):
		from erpnext.stock.doctype.quality_inspection.quality_inspection import QualityInspection

		item = make_test_item()
		(trigger,) = make_quality_trigger(
			item_code=item.name, inspection_basis="Each Quantity", events=[receipt_event("Block")]
		)
		entry = draft_receipt(item.name)

		def source(**fields):
			inspection = frappe.new_doc("Quality Inspection")
			inspection.update(
				{
					"reference_type": "Stock Entry",
					"reference_name": entry.name,
					"item_code": item.name,
					**fields,
				}
			)
			QualityInspection.set_inspection_source(inspection)
			return inspection.inspection_basis, inspection.quality_rule

		self.assertEqual(
			source(child_row_reference=entry.items[0].name), ("Each Quantity", trigger.describe())
		)
		# without a row there is no point to answer, so a sample is the deliberate default
		self.assertEqual(source(), ("Sample", None))

	def test_hand_made_inspection_records_the_rows_trigger(self):
		item = make_test_item()
		(trigger,) = make_quality_trigger(item_code=item.name, events=[receipt_event("Block")])
		entry = draft_receipt(item.name)

		# the row is bound on validate, then its point names the trigger
		inspection = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Stock Entry",
				"reference_name": entry.name,
				"item_code": item.name,
				"sample_size": 1,
				"manual_inspection": 1,
				"status": "Accepted",
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		).insert(ignore_permissions=True)
		self.assertEqual(inspection.child_row_reference, entry.items[0].name)
		self.assertEqual(inspection.quality_rule_source_type, "Item")
		self.assertEqual(inspection.quality_rule_source, item.name)
		self.assertEqual(inspection.quality_rule, trigger.describe())


def receipt_event(action):
	return {
		"document_type": "Stock Entry",
		"stock_entry_type": "Material Receipt",
		"direction": "Inbound",
		"action": action,
	}


def draft_receipt(*item_codes, qty=5, warehouse=REAL_WH):
	entry = frappe.new_doc("Stock Entry")
	entry.purpose = entry.stock_entry_type = "Material Receipt"
	entry.company = "_Test Company"
	for item_code in item_codes:
		entry.append(
			"items", {"item_code": item_code, "qty": qty, "t_warehouse": warehouse, "basic_rate": 100}
		)
	return entry.insert()


def offer(entry):
	return check_item_quality_inspection("Stock Entry", 0, [row.as_dict() for row in entry.items], entry.name)


class TestBundleComponentInspection(ERPNextTestSuite):
	def test_block_on_a_bundle_component_is_met_on_its_packed_row(self):
		from erpnext.controllers.stock_controller import make_quality_inspections

		delivery = bundle_delivery()
		packed_row = delivery.packed_items[0]
		self.assertRaises(frappe.ValidationError, delivery.submit)

		delivery.reload()
		rows = [row.as_dict() for row in (*delivery.items, *delivery.packed_items)]
		offered = check_item_quality_inspection("Delivery Note", 0, rows, delivery.name)
		self.assertTrue(next(row for row in offered if row["name"] == packed_row.name)["inspection_required"])

		[name] = make_quality_inspections(
			delivery.company,
			"Delivery Note",
			delivery.name,
			[{"item_code": packed_row.item_code, "child_row_reference": packed_row.name, "qty": 1}],
		)
		accept_inspection(name)
		self.assertEqual(frappe.db.get_value("Packed Item", packed_row.name, "quality_inspection"), name)

		delivery.reload()
		delivery.submit()
		self.assertEqual(delivery.docstatus, 1)

	def test_cancelled_inspection_clears_the_packed_row_link(self):
		delivery = bundle_delivery()
		packed_row = delivery.packed_items[0]

		inspection = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Outgoing",
				"reference_type": "Delivery Note",
				"reference_name": delivery.name,
				"item_code": packed_row.item_code,
				"inspected_by": frappe.session.user,
			}
		).insert()
		# the component has no item row, so the inspection binds its packed row
		self.assertEqual(inspection.child_row_reference, packed_row.name)

		accept_inspection(inspection.name)
		self.assertEqual(
			frappe.db.get_value("Packed Item", packed_row.name, "quality_inspection"), inspection.name
		)

		frappe.get_doc("Quality Inspection", inspection.name).cancel()
		self.assertFalse(frappe.db.get_value("Packed Item", packed_row.name, "quality_inspection"))


def bundle_delivery():
	"""A draft Delivery Note of a Product Bundle whose component a Block trigger guards."""
	from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
	from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
	from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

	component = make_test_item().name
	bundle = make_item(f"_Test QC Bundle {frappe.generate_hash(length=8)}", {"is_stock_item": 0}).name
	make_product_bundle(bundle, [component])
	make_quality_trigger(
		item_code=component,
		events=[{"document_type": "Delivery Note", "direction": "Outbound", "action": "Block"}],
	)
	make_stock_entry(item_code=component, target=REAL_WH, qty=5, basic_rate=100)
	return create_delivery_note(item_code=bundle, warehouse=REAL_WH, qty=1, rate=100, do_not_submit=True)


def accept_inspection(name):
	inspection = frappe.get_doc("Quality Inspection", name)
	inspection.update({"manual_inspection": 1, "status": "Accepted"})
	inspection.submit()
