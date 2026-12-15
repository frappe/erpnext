# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase, change_settings
from frappe.utils import nowdate

from erpnext.controllers.stock_controller import (
	QualityInspectionNotSubmittedError,
	QualityInspectionRejectedError,
	QualityInspectionRequiredError,
	make_quality_inspections,
)
from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.item.test_item import create_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

# test_records = frappe.get_test_records('Quality Inspection')


class TestQualityInspection(FrappeTestCase):
	def setUp(self):
		super().setUp()
		create_item("_Test Item with QA")
		frappe.db.set_value("Item", "_Test Item with QA", "inspection_required_before_delivery", 1)

	def test_qa_for_delivery(self):
		make_stock_entry(
			item_code="_Test Item with QA", target="_Test Warehouse - _TC", qty=1, basic_rate=100
		)
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)

		self.assertRaises(QualityInspectionRequiredError, dn.submit)

		qa = create_quality_inspection(
			reference_type="Delivery Note", reference_name=dn.name, status="Rejected"
		)
		dn.reload()
		self.assertRaises(QualityInspectionRejectedError, dn.submit)

		frappe.db.set_value("Quality Inspection", qa.name, "status", "Accepted")
		dn.reload()
		dn.submit()

		dn.reload()
		dn.cancel()
		qa.reload()
		qa.cancel()

	def test_qa_not_submit(self):
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		qa = create_quality_inspection(
			reference_type="Delivery Note", reference_name=dn.name, do_not_submit=True
		)
		dn.items[0].quality_inspection = qa.name
		self.assertRaises(QualityInspectionNotSubmittedError, dn.submit)

		qa.delete()
		dn.delete()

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
				"specification": "Iron Content",  # numeric reading
				"formula_based_criteria": 1,
				"acceptance_formula": "reading_1 > 0.35 and reading_1 < 0.50",
				"reading_1": "0.4",
			},
			{
				"specification": "Calcium Content",  # numeric reading
				"formula_based_criteria": 1,
				"acceptance_formula": "reading_1 > 0.20 and reading_1 < 0.50",
				"reading_1": "0.7",
			},
			{
				"specification": "Mg Content",  # numeric reading
				"formula_based_criteria": 1,
				"acceptance_formula": "mean < 0.9",
				"reading_1": "0.5",
				"reading_2": "0.7",
				"reading_3": "random text",  # check if random string input causes issues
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
		for item in dn.items:
			item.sample_size = item.qty

		quality_inspections = make_quality_inspections(dn.company, dn.doctype, dn.name, dn.items)
		self.assertEqual(len(dn.items), len(quality_inspections))

		# cleanup
		for qi in quality_inspections:
			frappe.delete_doc("Quality Inspection", qi)
		dn.delete()

	def test_rejected_qi_validation(self):
		"""Test if rejected QI blocks Stock Entry as per Stock Settings."""
		se = make_stock_entry(
			item_code="_Test Item with QA",
			target="_Test Warehouse - _TC",
			qty=1,
			basic_rate=100,
			inspection_required=True,
			do_not_submit=True,
		)

		readings = [{"specification": "Iron Content", "min_value": 0.1, "max_value": 0.9, "reading_1": "1.0"}]

		qa = create_quality_inspection(
			reference_type="Stock Entry", reference_name=se.name, readings=readings, status="Rejected"
		)

		frappe.db.set_single_value("Stock Settings", "action_if_quality_inspection_is_rejected", "Stop")
		se.reload()
		self.assertRaises(
			QualityInspectionRejectedError, se.submit
		)  # when blocked in Stock settings, block rejected QI

		frappe.db.set_single_value("Stock Settings", "action_if_quality_inspection_is_rejected", "Warn")
		se.reload()
		se.submit()  # when allowed in Stock settings, allow rejected QI

		# teardown
		se.reload()
		se.cancel()
		qa.reload()
		qa.cancel()
		frappe.db.set_single_value("Stock Settings", "action_if_quality_inspection_is_rejected", "Stop")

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

	@change_settings("System Settings", {"number_format": "#.###,##"})
	def test_diff_number_format(self):
		self.assertEqual(frappe.db.get_default("number_format"), "#.###,##")  # sanity check

		# Test QI based on acceptance values (Non formula)
		dn = create_delivery_note(item_code="_Test Item with QA", do_not_submit=True)
		readings = [
			{
				"specification": "Iron Content",  # numeric reading
				"min_value": 60,
				"max_value": 100,
				"reading_1": "70,000",
			},
			{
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

	def test_delete_quality_inspection_linked_with_stock_entry(self):
		item_code = create_item("_Test Cicuular Dependecy Item with QA").name

		se = make_stock_entry(
			item_code=item_code, target="_Test Warehouse - _TC", qty=1, basic_rate=100, do_not_submit=True
		)

		se.inspection_required = 1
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

		frappe.db.set_value(
			"Item",
			"_Test Item with QA",
			{"inspection_required_before_purchase": 1, "inspection_required_before_delivery": 1},
		)
		other_receipt = make_purchase_receipt(item_code="_Test Item with QA", do_not_submit=True)
		qa = create_quality_inspection(
			reference_type="Purchase Receipt", reference_name=other_receipt.name, inspection_type="Incoming"
		)

		delivery_note = create_delivery_note(item_code="_Test Item with QA", do_not_save=True)
		delivery_note.items[0].quality_inspection = qa.name
		self.assertRaises(frappe.ValidationError, delivery_note.insert)

	@change_settings("Stock Settings", {"action_if_quality_inspection_is_not_submitted": "Stop"})
	def test_second_qi_does_not_take_over_inspected_row(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		frappe.db.set_value("Item", "_Test Item with QA", "inspection_required_before_purchase", 1)
		receipt = make_purchase_receipt(item_code="_Test Item with QA", do_not_submit=True)
		first = create_quality_inspection(
			reference_type="Purchase Receipt", reference_name=receipt.name, inspection_type="Incoming"
		)
		receipt.reload()
		receipt.submit()

		second = create_quality_inspection(
			reference_type="Purchase Receipt",
			reference_name=receipt.name,
			inspection_type="Incoming",
			do_not_save=True,
		)
		self.assertRaises(frappe.ValidationError, second.save)
		self.assertEqual(
			frappe.db.get_value("Purchase Receipt Item", receipt.items[0].name, "quality_inspection"),
			first.name,
		)

	def test_batch_qi_links_to_its_batch_row(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item = make_item(
			properties={"is_stock_item": 1, "has_batch_no": 1, "inspection_required_before_purchase": 1}
		).name
		batches = [
			frappe.get_doc({"doctype": "Batch", "item": item, "batch_id": f"{item}-QI-{i}"}).insert().name
			for i in range(2)
		]

		receipt = make_purchase_receipt(item_code=item, qty=1, do_not_save=True, use_serial_batch_fields=1)
		receipt.items[0].batch_no = batches[0]
		second_row = receipt.items[0].as_dict().copy()
		second_row.update({"name": None, "idx": None, "batch_no": batches[1]})
		receipt.append("items", second_row)
		receipt.insert()

		qa = create_quality_inspection(
			item_code=item,
			reference_type="Purchase Receipt",
			reference_name=receipt.name,
			inspection_type="Incoming",
			do_not_submit=True,
			do_not_save=True,
		)
		qa.batch_no = batches[1]
		qa.save()

		self.assertEqual(qa.child_row_reference, receipt.items[1].name)

	def test_delete_cancelled_qi_after_its_receipt_is_deleted(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		frappe.db.set_value("Item", "_Test Item with QA", "inspection_required_before_purchase", 1)
		receipt = make_purchase_receipt(item_code="_Test Item with QA", do_not_submit=True)
		qa = create_quality_inspection(
			reference_type="Purchase Receipt", reference_name=receipt.name, inspection_type="Incoming"
		)
		qa.cancel()
		receipt.delete()

		qa.delete()
		self.assertFalse(frappe.db.exists("Quality Inspection", qa.name))

	def test_qi_of_submitted_receipt_cannot_be_cancelled(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		frappe.db.set_value("Item", "_Test Item with QA", "inspection_required_before_purchase", 1)
		receipt = make_purchase_receipt(item_code="_Test Item with QA", do_not_submit=True)
		qa = create_quality_inspection(
			reference_type="Purchase Receipt", reference_name=receipt.name, inspection_type="Incoming"
		)
		receipt.reload()
		receipt.submit()

		self.assertRaises(frappe.ValidationError, qa.cancel)

		receipt.cancel()
		qa.reload()
		qa.cancel()
		self.assertEqual(qa.docstatus, 2)

<<<<<<< HEAD
=======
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

>>>>>>> ac5f887 (test: quality inspection reference read permission)
	def test_job_card_cancel_ignores_its_quality_inspection(self):
		from unittest.mock import patch

		job_card = frappe.get_doc("Job Card", make_minimal_job_card(production_item="_Test Item"))
		with (
			patch.object(type(job_card), "update_work_order"),
			patch.object(type(job_card), "set_transferred_qty"),
		):
			job_card.on_cancel()

		self.assertIn("Quality Inspection", job_card.ignore_linked_doctypes)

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
		readings = {"specification": "Size", "min_value": 0, "max_value": 10, "reading_1": "5"}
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
