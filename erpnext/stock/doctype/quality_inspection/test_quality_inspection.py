# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors and Contributors
# See license.txt

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils import nowdate
from frappe.utils.number_format import NumberFormat

from erpnext.controllers.stock_controller import (
	QualityInspectionNotSubmittedError,
	QualityInspectionRejectedError,
	QualityInspectionRequiredError,
	make_quality_inspections,
)
from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.item.test_item import create_item
from erpnext.stock.doctype.quality_inspection.quality_inspection import (
	get_reading_separators,
	parse_reading,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.serial_batch_bundle import get_serial_nos_from_bundle
from erpnext.tests.utils import ERPNextTestSuite


@contextmanager
def user_number_format(number_format):
	"""Temporarily set the session user's own number format."""
	user = frappe.session.user
	previous = frappe.db.get_value("DefaultValue", {"parent": user, "defkey": "number_format"}, "defvalue")
	frappe.defaults.set_user_default("number_format", number_format)
	try:
		yield
	finally:
		if previous:
			frappe.defaults.set_user_default("number_format", previous)
		else:
			frappe.defaults.clear_user_default("number_format")


class TestNonNumericAcceptance(ERPNextTestSuite):
	def test_acceptance_value_comparison_is_case_insensitive(self):
		create_quality_inspection_parameter("_Test Casefold Parameter")
		inspection = frappe.new_doc("Quality Inspection")
		reading = inspection.append(
			"readings",
			{
				"specification": "_Test Casefold Parameter",
				"numeric": 0,
				"value": "Yes",
				"reading_value": " yes ",
			},
		)

		# "yes" with different casing/whitespace passes a criteria of "Yes"
		inspection.set_status_based_on_acceptance_values(reading)
		self.assertEqual(reading.status, "Accepted")

		reading.reading_value = "no"
		inspection.set_status_based_on_acceptance_values(reading)
		self.assertEqual(reading.status, "Rejected")

		# an unrecorded reading is a draft in progress, not a rejection
		reading.reading_value = "  "
		reading.status = "Accepted"
		inspection.set_status_based_on_acceptance_values(reading)
		self.assertEqual(reading.status, "Accepted")


class TestReadingsGrid(ERPNextTestSuite):
	def test_a_reading_is_always_enterable_from_the_grid(self):
		"""Whichever way `numeric` is set, the grid must still offer somewhere to
		record the reading — the numeric and non-numeric inputs hide on opposite
		conditions, so dropping either leaves the row with nothing to fill in."""
		meta = frappe.get_meta("Quality Inspection Reading")
		inputs = {"reading_1": 1, "reading_value": 0}

		for fieldname, numeric in inputs.items():
			field = meta.get_field(fieldname)
			self.assertTrue(
				field.in_list_view,
				f"{fieldname} must stay in the readings grid; it is the only input a "
				f"row with numeric={numeric} has",
			)

		self.assertLessEqual(
			sum(field.columns or 0 for field in meta.fields if field.in_list_view),
			11,
			"the readings grid must fit the 11 columns a child table can show",
		)


class TestQualityInspection(ERPNextTestSuite):
	def setUp(self):
		super().setUp()
		create_item("_Test Item with QA")

	def test_doc_update_published_for_reference_on_submit(self):
		"""Submitting a QI publishes doc_update so open reference forms resync their timestamp."""
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		qa = create_quality_inspection(
			reference_type="Delivery Note", reference_name=dn.name, do_not_submit=True
		)

		with patch.object(frappe, "publish_realtime") as publish_realtime:
			qa.submit()

		reference_updates = [
			call
			for call in publish_realtime.call_args_list
			if call.args and call.args[0] == "doc_update" and call.kwargs.get("docname") == dn.name
		]
		self.assertEqual(len(reference_updates), 1)

		message = reference_updates[0].args[1]
		self.assertEqual(message["doctype"], "Delivery Note")
		self.assertEqual(message["modified"], frappe.db.get_value("Delivery Note", dn.name, "modified"))

	def test_value_based_qi_readings(self):
		# Test QI based on acceptance values (Non formula)
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		readings = [
			{
				"numeric": 1,
				"specification": "Iron Content",  # numeric reading
				"min_value": 0.1,
				"max_value": 0.9,
				"reading_1": "0.4",
			},
			{
				"specification": "Particle Inspection Needed",  # non-numeric reading
				"numeric": 0,
				"value": "Yes",
				"reading_value": "Yes",
			},
		]

		qa = create_quality_inspection(
			reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
		)

		qa.save()

		# status must be auto set as per formula
		self.assertEqual(qa.readings[0].status, "Accepted")
		self.assertEqual(qa.readings[1].status, "Accepted")

		qa.delete()
		dn.delete()

	def test_formula_based_qi_readings(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		readings = [
			{
				"numeric": 1,
				"specification": "Iron Content",  # numeric reading
				"formula_based_criteria": 1,
				"acceptance_formula": "reading_1 > 0.35 and reading_1 < 0.50",
				"reading_1": "0.4",
			},
			{
				"numeric": 1,
				"specification": "Calcium Content",  # numeric reading
				"formula_based_criteria": 1,
				"acceptance_formula": "reading_1 > 0.20 and reading_1 < 0.50",
				"reading_1": "0.7",
			},
			{
				"numeric": 1,
				"specification": "Mg Content",  # numeric reading
				"formula_based_criteria": 1,
				"acceptance_formula": "mean < 0.9",
				"reading_1": "0.5",
				"reading_2": "0.7",
			},
			{
				"specification": "Calcium Content",  # non-numeric reading
				"formula_based_criteria": 1,
				"numeric": 0,
				"acceptance_formula": "reading_value in ('Grade A', 'Grade B', 'Grade C')",
				"reading_value": "Grade B",
			},
		]

		qa = create_quality_inspection(
			reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
		)

		qa.save()

		# status must be auto set as per formula
		self.assertEqual(qa.readings[0].status, "Accepted")
		self.assertEqual(qa.readings[1].status, "Rejected")
		self.assertEqual(qa.readings[2].status, "Accepted")
		self.assertEqual(qa.readings[3].status, "Accepted")

		qa.delete()
		dn.delete()

	def test_make_quality_inspections_from_linked_document(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		if dn.doctype in ["Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"]:
			inspection_type = "Incoming"
		else:
			inspection_type = "Outgoing"
		for item in dn.items:
			item.sample_size = item.qty
		quality_inspections = make_quality_inspections(
			dn.company, dn.doctype, dn.name, dn.items, inspection_type
		)
		self.assertEqual(len(dn.items), len(quality_inspections))

		# cleanup
		for qi in quality_inspections:
			frappe.delete_doc("Quality Inspection", qi)
		dn.delete()

	def test_qi_status(self):
		make_stock_entry(
			item_code="_Test Item with QA", target="_Test Warehouse - _TC", qty=1, basic_rate=100
		)
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		qa = create_quality_inspection(
			reference_type="Delivery Note", reference_name=dn.name, status="Accepted", do_not_save=True
		)
		qa.readings[0].manual_inspection = 1
		qa.save()

		# Case - 1: When there are one or more readings with rejected status and parent manual inspection is unchecked, then parent status should be set to rejected.
		qa.status = "Accepted"
		qa.manual_inspection = 0
		qa.readings[0].status = "Rejected"
		qa.save()
		self.assertEqual(qa.status, "Rejected")

		# Case - 2: When all readings have accepted status and parent manual inspection is unchecked, then parent status should be set to accepted.
		qa.status = "Rejected"
		qa.manual_inspection = 0
		qa.readings[0].status = "Accepted"
		qa.save()
		self.assertEqual(qa.status, "Accepted")

		# Case - 3: When parent manual inspection is checked, then parent status should not be changed.
		qa.status = "Accepted"
		qa.manual_inspection = 1
		qa.readings[0].status = "Rejected"
		qa.save()
		self.assertEqual(qa.status, "Accepted")

	@ERPNextTestSuite.change_settings("System Settings", {"number_format": "#.###,##"})
	def test_diff_number_format(self):
		self.assertEqual(frappe.db.get_default("number_format"), "#.###,##")  # sanity check

		# Test QI based on acceptance values (Non formula)
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		readings = [
			{
				"numeric": 1,
				"specification": "Iron Content",  # numeric reading
				"min_value": 60,
				"max_value": 100,
				"reading_1": "70,000",
			},
			{
				"numeric": 1,
				"specification": "Iron Content",  # numeric reading
				"min_value": 60,
				"max_value": 100,
				"reading_1": "1.100,00",
			},
		]

		qa = create_quality_inspection(
			reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
		)

		qa.save()

		# status must be auto set as per formula
		self.assertEqual(qa.readings[0].status, "Accepted")
		self.assertEqual(qa.readings[1].status, "Rejected")

		qa.delete()
		dn.delete()

	def test_non_numeric_reading(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		create_quality_inspection_parameter("Density")

		readings = [
			{
				"numeric": 1,
				"specification": "Density",
				"min_value": 1.15,
				"max_value": 1.20,
				"reading_1": "random text",
			}
		]
		qa = create_quality_inspection(
			reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
		)

		self.assertRaises(frappe.ValidationError, qa.save)

		dn.delete()

	def test_non_numeric_reading_in_formula_based_criteria(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		create_quality_inspection_parameter("Density")

		readings = [
			{
				"numeric": 1,
				"specification": "Density",
				"formula_based_criteria": 1,
				"acceptance_formula": "mean < 0.9",
				"reading_1": "0.5",
				"reading_2": "0.7",
				"reading_3": "random text",
			}
		]
		qa = create_quality_inspection(
			reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
		)

		self.assertRaises(frappe.ValidationError, qa.save)

		dn.delete()

	def test_manual_inspection_reading_is_not_number_checked(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		create_quality_inspection_parameter("Density")

		readings = [
			{
				"numeric": 1,
				"specification": "Density",
				"manual_inspection": 1,
				"status": "Accepted",
				"min_value": 1.15,
				"max_value": 1.20,
				"reading_1": "1.15 g/cm3",
			}
		]
		qa = create_quality_inspection(
			reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
		)
		qa.save()

		self.assertEqual(qa.readings[0].status, "Accepted")

		qa.delete()
		dn.delete()

	def test_reading_in_comma_decimal_number_format(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		create_quality_inspection_parameter("Density")

		readings = [
			{
				"numeric": 1,
				"specification": "Density",
				"min_value": 1.15,
				"max_value": 1.20,
				"reading_1": "1,15",
			}
		]
		with user_number_format("#.###,##"):
			qa = create_quality_inspection(
				reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
			)
			qa.save()

			self.assertEqual(qa.readings[0].status, "Accepted")
			self.assertEqual(qa.status, "Accepted")

		qa.delete()
		dn.delete()

	def test_reading_in_space_grouped_number_format(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		create_quality_inspection_parameter("Density")

		readings = [
			{
				"numeric": 1,
				"specification": "Density",
				"min_value": 1.15,
				"max_value": 1.20,
				"reading_1": "1,15",
			}
		]
		with user_number_format("# ###,##"):
			qa = create_quality_inspection(
				reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
			)
			qa.save()

			self.assertEqual(qa.readings[0].status, "Accepted")
			self.assertEqual(qa.status, "Accepted")

		qa.delete()
		dn.delete()

	def test_reading_in_wrong_decimal_number_format(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		create_quality_inspection_parameter("Density")

		readings = [
			{
				"numeric": 1,
				"specification": "Density",
				"min_value": 1.15,
				"max_value": 1.20,
				"reading_1": "1.15",
			}
		]
		with user_number_format("#.###,##"):
			qa = create_quality_inspection(
				reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
			)

			self.assertRaises(frappe.ValidationError, qa.save)

		dn.delete()

	def test_reading_with_comma_in_dot_decimal_number_format(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		create_quality_inspection_parameter("Density")

		readings = [
			{
				"numeric": 1,
				"specification": "Density",
				"min_value": 1.15,
				"max_value": 1.20,
				"reading_1": "1,15",
			}
		]
		with user_number_format("#,###.##"):
			qa = create_quality_inspection(
				reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
			)

			self.assertRaises(frappe.ValidationError, qa.save)

		dn.delete()

	@ERPNextTestSuite.change_settings("System Settings", {"number_format": "#,###.##"})
	def test_reading_number_format_prefers_the_user_over_the_system(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		create_quality_inspection_parameter("Density")

		readings = [
			{
				"numeric": 1,
				"specification": "Density",
				"min_value": 1.15,
				"max_value": 1.20,
				"reading_1": "1,15",
			}
		]
		with user_number_format("#.###,##"):
			qa = create_quality_inspection(
				reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
			)
			qa.save()

			self.assertEqual(qa.readings[0].status, "Accepted")

		qa.delete()
		dn.delete()

	def test_stored_reading_stays_submittable_in_another_number_format(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		create_quality_inspection_parameter("Density")

		readings = [
			{
				"numeric": 1,
				"specification": "Density",
				"min_value": 1.15,
				"max_value": 1.20,
				"reading_1": "1,15",
			}
		]
		with user_number_format("#.###,##"):
			qa = create_quality_inspection(
				reference_type="Delivery Note", reference_name=dn.name, readings=readings, do_not_save=True
			)
			qa.save()

		with user_number_format("#,###.##"):
			qa.reload()
			qa.submit()

		self.assertEqual(qa.docstatus, 1)

		qa.cancel()
		qa.delete()
		dn.delete()

	def test_parse_reading_in_every_number_format(self):
		accepted = [
			("#,###.##", "1.15", 1.15),
			("#,###.##", "1,234.56", 1234.56),
			("#,##,###.##", "12,34,567.89", 1234567.89),
			("#,###.###", "1,234.567", 1234.567),
			("#.###,##", "1,15", 1.15),
			("#.###,##", "1.234,56", 1234.56),
			("# ###,##", "1,15", 1.15),
			("# ###,##", "1.15", 1.15),
			("# ###,##", "1 234,56", 1234.56),
			("# ###.##", "1 234.56", 1234.56),
			("#'###.##", "1'234.56", 1234.56),
			("#, ###.##", "1, 234.56", 1234.56),
			("#.########", "1.15", 1.15),
			("#,###", "1.5", 1.5),
			("#,###", "1,500", 1500.0),
			("#.###", "1.5", 1.5),
			("#.###", "1.500", 1.5),
			("#,###.##", "-1,234.56", -1234.56),
		]
		refused = [
			("#,###.##", "1,15"),
			("#.###,##", "1.15"),
			("#,###.##", "--1.15"),
			("#,###.##", "1²"),
			("#,###.##", "nan"),
			("#,###.##", "random text"),
			("#,###", "1,50"),
		]

		for number_format, value, expected in accepted:
			decimal_str, comma_str = get_reading_separators(NumberFormat.from_string(number_format))
			with self.subTest(number_format=number_format, value=value):
				self.assertEqual(parse_reading(value, decimal_str, comma_str), expected)

		for number_format, value in refused:
			decimal_str, comma_str = get_reading_separators(NumberFormat.from_string(number_format))
			with self.subTest(number_format=number_format, value=value):
				self.assertIsNone(parse_reading(value, decimal_str, comma_str))

	def test_delete_quality_inspection_linked_with_stock_entry(self):
		item_code = create_item("_Test Cicuular Dependecy Item with QA").name

		se = make_stock_entry(
			item_code=item_code, target="_Test Warehouse - _TC", qty=1, basic_rate=100, do_not_submit=True
		)

		se.save()

		qa = create_quality_inspection(
			item_code=item_code, reference_type="Stock Entry", reference_name=se.name, do_not_submit=True
		)

		se.reload()
		se.items[0].quality_inspection = qa.name
		se.save()

		qa.delete()

		se.reload()

		qc = se.items[0].quality_inspection
		self.assertFalse(qc)

		se.delete()

	def test_qi_of_another_document_or_item_is_refused(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		other_receipt = make_purchase_receipt(item_code="_Test Item with QA", do_not_submit=True)
		qa = create_quality_inspection(
			reference_type="Purchase Receipt", reference_name=other_receipt.name, inspection_type="Incoming"
		)

		delivery_note = create_delivery_note(item_code="_Test Item with QA", do_not_save=True)
		delivery_note.items[0].quality_inspection = qa.name
		self.assertRaises(frappe.ValidationError, delivery_note.insert)

	def test_batch_qi_links_to_its_batch_row_or_row_without_batch(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
		from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
			make_serial_batch_bundle,
		)

		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1}).name
		other_batch, batch = (
			frappe.get_doc({"doctype": "Batch", "item": item, "batch_id": f"{item}-QI-{i}"}).insert().name
			for i in range(2)
		)

		def make_rejected_row(qty, rejected_batch, batch_no=None):
			row = make_purchase_receipt(
				item_code=item, qty=qty, rejected_qty=1, batch_no=batch_no, do_not_save=True
			).items[0]
			row.rejected_serial_and_batch_bundle = make_serial_batch_bundle(
				{
					"item_code": item,
					"warehouse": row.rejected_warehouse,
					"qty": 1,
					"batches": frappe._dict({rejected_batch: 1}),
					"voucher_type": "Purchase Receipt",
					"do_not_submit": 1,
				}
			).name
			return row.as_dict() | {"name": None, "idx": None}

		receipt = make_purchase_receipt(item_code=item, qty=1, batch_no=batch, do_not_save=True)
		batch_row = receipt.items[0].as_dict() | {"name": None, "idx": None}
		receipt.set(
			"items",
			[
				make_rejected_row(1, batch, batch_no=other_batch),
				make_rejected_row(0, other_batch),
				batch_row | {"serial_and_batch_bundle": None, "use_serial_batch_fields": 1},
				make_rejected_row(1, batch),
				batch_row,
				make_rejected_row(0, batch),
			],
		)
		receipt.insert()

		# this batch accepted, this batch fully rejected, no batch, no accepted batch with this batch rejected
		for expected_row in (receipt.items[4], receipt.items[5], receipt.items[2], receipt.items[3]):
			qa = create_quality_inspection(
				item_code=item,
				reference_type="Purchase Receipt",
				reference_name=receipt.name,
				inspection_type="Incoming",
				do_not_submit=True,
				do_not_save=True,
			)
			qa.batch_no = batch
			qa.submit()
			self.assertEqual(qa.child_row_reference, expected_row.name)
			self.assertEqual(
				frappe.db.get_value("Purchase Receipt Item", expected_row.name, "quality_inspection"), qa.name
			)

	def test_item_query_for_job_card_respects_permissions(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.stock.doctype.quality_inspection.quality_inspection import item_query

		job_card = make_minimal_job_card(production_item="_Test Item")
		args = ("Item", "", "name", 0, 20)

		self.assertFalse(item_query(*args, {"reference_doctype": "Job Card"}))
		self.assertEqual(
			[
				row[0]
				for row in item_query(*args, {"reference_doctype": "Job Card", "reference_name": job_card})
			],
			["_Test Item"],
		)

		user = create_user("test_qi_item_query@example.com", "Website Manager")
		frappe.set_user(user.name)
		try:
			self.assertRaises(
				frappe.PermissionError,
				item_query,
				*args,
				{"reference_doctype": "Job Card", "reference_name": job_card},
			)
		finally:
			frappe.set_user("Administrator")

	def test_item_query_for_stock_entry_respects_permissions(self):
		from erpnext.stock.doctype.quality_inspection.quality_inspection import item_query
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		stock_entry = make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=1, basic_rate=100, do_not_submit=True
		)
		args = ("Item", "", "name", 0, 20)
		filters = {"reference_doctype": "Stock Entry", "reference_name": stock_entry.name}
		stock_user = make_fenced_user("qi-stock-entry-reader@example.com", ["Stock User"])
		other_user = make_fenced_user("qi-stock-entry-other@example.com", ["Website Manager"])

		with as_user(stock_user):
			self.assertEqual([row[0] for row in item_query(*args, filters)], ["_Test Item"])

		with as_user(other_user):
			for reference_name in (stock_entry.name, "_Test Missing Stock Entry"):
				self.assertRaises(
					frappe.PermissionError, item_query, *args, {**filters, "reference_name": reference_name}
				)
			self.assertEqual(item_query(*args, {**filters, "reference_name": {"name": stock_entry.name}}), [])

	def test_qi_requires_read_permission_on_reference(self):
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		create_quality_inspection_parameter("Size")
		user = make_fenced_user("qi-reference-reader@example.com", ["Quality Manager"])

		with as_user(user):
			self.assertRaises(
				frappe.PermissionError,
				create_quality_inspection,
				reference_type="Delivery Note",
				reference_name=dn.name,
				do_not_submit=True,
			)


class TestManualUnitEntry(ERPNextTestSuite):
	def test_manual_unit_entry_keeps_its_status(self):
		create_quality_inspection_parameter("_Test Manual Unit Parameter")
		inspection = frappe.new_doc("Quality Inspection")
		for unit_no, manual in ((1, 1), (2, 0)):
			inspection.append(
				"unit_readings",
				{
					"unit_no": unit_no,
					"specification": "_Test Manual Unit Parameter",
					"numeric": 1,
					"min_value": 0,
					"max_value": 0.5,
					"reading_value": "0.9",
					"status": "Accepted",
					"manual_inspection": manual,
				},
			)

		inspection.evaluate_unit_entry_statuses()

		# a deviation-approved unit keeps its hand-set verdict, reading on record
		self.assertEqual(inspection.unit_readings[0].status, "Accepted")
		self.assertEqual(inspection.unit_readings[1].status, "Rejected")

	def test_manual_unit_entry_needs_no_reading(self):
		inspection = frappe.new_doc("Quality Inspection")
		inspection.inspection_basis = "Each Quantity"
		inspection.unit_quantity = 2
		inspection.append(
			"unit_readings",
			{
				"unit_no": 1,
				"specification": "_Test Manual Unit Parameter",
				"reading_value": "0.3",
				"status": "Accepted",
			},
		)
		inspection.append(
			"unit_readings",
			{
				"unit_no": 2,
				"specification": "_Test Manual Unit Parameter",
				"status": "Rejected",
				"manual_inspection": 1,
			},
		)
		inspection.validate_unit_readings_complete()

		# unchecked, the same blank row is an untouched unit and is refused
		inspection.unit_readings[1].manual_inspection = 0
		self.assertRaises(frappe.ValidationError, inspection.validate_unit_readings_complete)


class TestUnitAutoNumbering(ERPNextTestSuite):
	def test_rows_number_themselves_from_serials(self):
		inspection = frappe.new_doc("Quality Inspection")
		for specification, serial in (("P", "S-1"), ("Q", "S-1"), ("P", "S-2"), ("P", None)):
			inspection.append(
				"unit_readings",
				{"specification": specification, "serial_no": serial, "status": "Accepted"},
			)
		inspection.unit_readings[3].unit_no = 9

		inspection.assign_unit_numbers_from_serials()

		# same serial, same unit; a new serial takes the next free number;
		# a hand-numbered serial-less row keeps its number
		self.assertEqual([entry.unit_no for entry in inspection.unit_readings], [10, 10, 11, 9])


class TestSampleWithinDecided(ERPNextTestSuite):
	def test_oversized_sample_is_refused_on_save(self):
		inspection = frappe.new_doc("Quality Inspection")
		inspection.inspection_basis = "Sample"
		inspection.sample_size = 4
		inspection.decided_quantity = 3
		self.assertRaises(frappe.ValidationError, inspection.validate_sample_within_decided)

		inspection.decided_quantity = 4
		inspection.validate_sample_within_decided()


class TestQualityInspectionJobCardReference(ERPNextTestSuite):
	def test_qi_updates_job_card_reference(self):
		"""Submitting a QI with reference_type 'Job Card' writes its name onto the
		Job Card's quality_inspection field (the Job Card branch of
		QualityInspection.update_qc_reference)."""
		# Job Card whose production_item matches the QI item_code -> must be updated.
		matching_jc = make_minimal_job_card(production_item="_Test Item")
		# Job Card with a different production_item -> the production_item filter must
		# keep it untouched.
		other_item = create_item("_Test Item for QC " + frappe.utils.random_string(6)).name
		non_matching_jc = make_minimal_job_card(production_item=other_item)

		qa = create_quality_inspection(
			item_code="_Test Item",
			reference_type="Job Card",
			reference_name=matching_jc,
		)

		# The converted UPDATE wrote the QI name onto the matching Job Card.
		self.assertEqual(
			frappe.db.get_value("Job Card", matching_jc, "quality_inspection"),
			qa.name,
		)
		# The production_item filter excluded the Job Card with a different item.
		self.assertFalse(frappe.db.get_value("Job Card", non_matching_jc, "quality_inspection"))

	def test_job_card_cancel_ignores_its_quality_inspection(self):
		from unittest.mock import patch

		job_card = frappe.get_doc("Job Card", make_minimal_job_card(production_item="_Test Item"))
		with (
			patch.object(type(job_card), "update_work_order"),
			patch.object(type(job_card), "set_transferred_qty"),
		):
			job_card.on_cancel()

		self.assertIn("Quality Inspection", job_card.ignore_linked_doctypes)

	def test_qi_job_card_reference_respects_production_item(self):
		"""A QI referencing a Job Card whose production_item does not match the
		QI's item_code is refused outright, so the Job Card stays untouched."""
		create_item("_Test Item")
		mismatch_item = create_item("_Test Item Mismatch QC " + frappe.utils.random_string(6)).name

		# Job Card produces a different item than the QI's item_code.
		jc = make_minimal_job_card(production_item=mismatch_item)

		self.assertRaises(
			frappe.ValidationError,
			create_quality_inspection,
			item_code="_Test Item",
			reference_type="Job Card",
			reference_name=jc,
		)
		self.assertFalse(frappe.db.get_value("Job Card", jc, "quality_inspection"))

	def test_job_card_qi_keeps_manually_rejected_reading(self):
		create_quality_inspection_parameter("Finish")
		parameter = {"specification": "Finish", "numeric": 0, "value": "OK"}
		if not frappe.db.exists("Quality Inspection Template", "_Test QI Template Finish"):
			frappe.get_doc(
				{
					"doctype": "Quality Inspection Template",
					"quality_inspection_template_name": "_Test QI Template Finish",
					"item_quality_inspection_parameter": [parameter],
				}
			).insert()
		item = create_item("_Test Item QI Finish")
		item.db_set("quality_inspection_template", "_Test QI Template Finish")

		qa = create_quality_inspection(
			item_code=item.name,
			inspection_type="In Process",
			reference_type="Job Card",
			reference_name=make_minimal_job_card(production_item=item.name),
			readings=[
				dict(parameter, reading_value="Scratched", manual_inspection=1, status="Rejected"),
			],
			do_not_submit=True,
		)

		self.assertEqual(qa.readings[0].status, "Rejected")
		self.assertEqual(qa.status, "Rejected")

	def test_job_card_qi_uses_criteria_of_its_own_template(self):
		create_quality_inspection_parameter("Length")
		item_template = make_qi_template("_Test QI Template Item Length", min_value=0, max_value=100)
		operation_template = make_qi_template("_Test QI Template Operation Length", min_value=5, max_value=10)
		item = create_item("_Test Item QI Template Length")
		item.db_set("quality_inspection_template", item_template)

		qa = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "In Process",
				"reference_type": "Job Card",
				"reference_name": make_minimal_job_card(production_item=item.name),
				"item_code": item.name,
				"quality_inspection_template": operation_template,
				"sample_size": 1,
				"inspected_by": "Administrator",
				"readings": [
					{
						"specification": "Length",
						"numeric": 1,
						"min_value": 5,
						"max_value": 10,
						"reading_1": "50",
					}
				],
			}
		).insert()

		self.assertEqual((qa.readings[0].min_value, qa.readings[0].max_value), (5, 10))
		self.assertEqual(qa.readings[0].status, "Rejected")
		self.assertEqual(qa.status, "Rejected")


def make_qi_template(name, min_value, max_value):
	if not frappe.db.exists("Quality Inspection Template", name):
		frappe.get_doc(
			{
				"doctype": "Quality Inspection Template",
				"quality_inspection_template_name": name,
				"item_quality_inspection_parameter": [
					{"specification": "Length", "numeric": 1, "min_value": min_value, "max_value": max_value}
				],
			}
		).insert()

	return name


def make_minimal_job_card(production_item):
	"""db_insert a minimal submitted Job Card row carrying only the columns the
	converted UPDATE reads (name, production_item, quality_inspection, modified)."""
	jc = frappe.new_doc("Job Card")
	jc.name = "_T-Job Card-" + frappe.utils.random_string(10)
	jc.flags.name_set = True
	jc.production_item = production_item
	jc.company = "_Test Company"
	jc.for_quantity = 1
	jc.docstatus = 1
	jc.db_insert()
	return jc.name


def create_quality_inspection(**args):
	args = frappe._dict(args)
	qa = frappe.new_doc("Quality Inspection")
	qa.report_date = nowdate()
	qa.inspection_type = args.inspection_type or "Outgoing"
	qa.reference_type = args.reference_type
	qa.reference_name = args.reference_name
	qa.item_code = args.item_code or "_Test Item with QA"
	qa.sample_size = 1
	qa.inspected_by = frappe.session.user
	qa.status = args.status or "Accepted"

	if not args.readings:
		create_quality_inspection_parameter("Size")
		readings = {"specification": "Size", "numeric": 1, "min_value": 0, "max_value": 10, "reading_1": "5"}
		if args.status == "Rejected":
			readings["reading_1"] = "12"  # status is auto set in child on save
	else:
		readings = args.readings

	if isinstance(readings, list):
		for entry in readings:
			create_quality_inspection_parameter(entry["specification"])
			qa.append("readings", entry)
	else:
		qa.append("readings", readings)

	if not args.do_not_save:
		qa.save()
		if not args.do_not_submit:
			qa.submit()

	return qa


def create_quality_inspection_parameter(parameter):
	if not frappe.db.exists("Quality Inspection Parameter", parameter):
		frappe.get_doc(
			{"doctype": "Quality Inspection Parameter", "parameter": parameter, "description": parameter}
		).insert()
