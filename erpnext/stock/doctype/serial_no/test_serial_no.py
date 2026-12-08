# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

# ERPNext - web based ERP (http://erpnext.com)
# For license information, please see license.txt


from unittest.mock import patch

import frappe
from frappe import _dict

from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
)
from erpnext.stock.doctype.serial_no.serial_no import *
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_entry.test_stock_entry import make_serialized_item
from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
from erpnext.tests.utils import ERPNextTestSuite


class TestSerialNo(ERPNextTestSuite):
	def setUp(self):
		self.load_test_records("Stock Entry")

	def test_cannot_create_direct(self):
		frappe.delete_doc_if_exists("Serial No", "_TCSER0001")

		sr = frappe.new_doc("Serial No")
		sr.item_code = "_Test Serialized Item"
		sr.warehouse = "_Test Warehouse - _TC"
		sr.serial_no = "_TCSER0001"
		sr.purchase_rate = 10
		sr.company = "_Test Company"
		self.assertRaises(SerialNoCannotCreateDirectError, sr.insert)

		sr.warehouse = None
		sr.insert()
		self.assertTrue(sr.name)

		sr.warehouse = "_Test Warehouse - _TC"
		self.assertTrue(SerialNoCannotCannotChangeError, sr.save)

	def test_cancelled_stock_reconciliation_marks_serials_inactive(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.serial_batch_bundle import get_serial_nos_from_bundle

		item_code = make_item(
			properties={"has_serial_no": 1, "is_stock_item": 1, "serial_no_series": "SNRECO-.#####"}
		).name
		reco = create_stock_reconciliation(
			item_code=item_code, warehouse="_Test Warehouse - _TC", qty=2, rate=100
		)
		serial_nos = get_serial_nos_from_bundle(reco.items[0].serial_and_batch_bundle)
		reco.cancel()

		for serial_no in serial_nos:
			self.assertEqual(frappe.db.get_value("Serial No", serial_no, "status"), "Inactive")

	def test_purchase_return_marks_serial_inactive(self):
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_return
		from erpnext.stock.serial_batch_bundle import get_serial_nos_from_bundle

		item_code = make_item(
			properties={
				"has_serial_no": 1,
				"is_stock_item": 1,
				"serial_no_series": "SNPRET-.#####",
				"warranty_period": 365,
			}
		).name
		receipt = make_purchase_receipt(item_code=item_code, qty=1)
		serial_no = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)[0]

		make_purchase_return(receipt.name).submit()

		status, warranty_expiry_date = frappe.db.get_value(
			"Serial No", serial_no, ["status", "warranty_expiry_date"]
		)
		self.assertEqual((status, warranty_expiry_date), ("Inactive", None))

	def test_stock_managed_fields_cannot_be_edited(self):
		from erpnext.stock.serial_batch_bundle import get_serial_nos_from_bundle

		item_code = make_item(
			properties={"has_serial_no": 1, "is_stock_item": 1, "serial_no_series": "SNEDIT-.#####"}
		).name
		receipt = make_purchase_receipt(item_code=item_code, qty=1)
		serial_no = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)[0]

		for fieldname, value in (
			("status", "Inactive"),
			("purchase_rate", 1),
			("customer", "_Test Customer"),
		):
			doc = frappe.get_doc("Serial No", serial_no)
			doc.set(fieldname, value)
			self.assertRaises(SerialNoCannotCannotChangeError, doc.save)

	def test_inter_company_transfer(self):
		se = make_serialized_item(self, target_warehouse="_Test Warehouse - _TC")
		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)

		create_delivery_note(item_code="_Test Serialized Item With Series", qty=1, serial_no=[serial_nos[0]])

		serial_no = frappe.get_doc("Serial No", serial_nos[0])

		# check Serial No details after delivery
		self.assertEqual(serial_no.warehouse, None)

		wh = create_warehouse("_Test Warehouse", company="_Test Company 1")
		make_purchase_receipt(
			item_code="_Test Serialized Item With Series",
			qty=1,
			serial_no=[serial_nos[0]],
			company="_Test Company 1",
			warehouse=wh,
		)

		serial_no.reload()

		# check Serial No details after purchase in second company
		self.assertEqual(serial_no.warehouse, wh)

	def test_inter_company_transfer_intermediate_cancellation(self):
		"""
		Receive into and Deliver Serial No from one company.
		Then Receive into and Deliver from second company.
		Try to cancel intermediate receipts/deliveries to test if it is blocked.
		"""
		se = make_serialized_item(self, target_warehouse="_Test Warehouse - _TC")
		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)

		sn_doc = frappe.get_doc("Serial No", serial_nos[0])

		# check Serial No details after purchase in first company
		self.assertEqual(sn_doc.warehouse, "_Test Warehouse - _TC")

		dn = create_delivery_note(
			item_code="_Test Serialized Item With Series", qty=1, serial_no=[serial_nos[0]]
		)
		sn_doc.reload()
		# check Serial No details after delivery from **first** company
		self.assertEqual(sn_doc.warehouse, None)

		# try cancelling the first Serial No Receipt, even though it is delivered
		# block cancellation is Serial No is out of the warehouse
		self.assertRaises(frappe.ValidationError, se.cancel)

		# receive serial no in second company
		wh = create_warehouse("_Test Warehouse", company="_Test Company 1")
		pr = make_purchase_receipt(
			item_code="_Test Serialized Item With Series",
			qty=1,
			serial_no=[serial_nos[0]],
			company="_Test Company 1",
			warehouse=wh,
		)
		sn_doc.reload()

		self.assertEqual(sn_doc.warehouse, wh)
		# try cancelling the delivery from the first company
		# block cancellation as Serial No belongs to different company
		self.assertRaises(frappe.ValidationError, dn.cancel)

		# deliver from second company
		create_delivery_note(
			item_code="_Test Serialized Item With Series",
			qty=1,
			serial_no=[serial_nos[0]],
			company="_Test Company 1",
			warehouse=wh,
			cost_center="_Test Company 1 - _TC1",
		)
		sn_doc.reload()

		# check Serial No details after delivery from **second** company
		self.assertEqual(sn_doc.warehouse, None)

		# cannot cancel any intermediate document before last Delivery Note
		self.assertRaises(frappe.ValidationError, se.cancel)
		self.assertRaises(frappe.ValidationError, dn.cancel)
		self.assertRaises(frappe.ValidationError, pr.cancel)

	def test_inter_company_transfer_fallback_on_cancel(self):
		"""
		Test Serial No state changes on cancellation.
		If Delivery cancelled, it should fall back on last Receipt in the same company.
		If Receipt is cancelled, it should be Inactive in the same company.
		"""
		# Receipt in **first** company
		se = make_serialized_item(self, target_warehouse="_Test Warehouse - _TC")
		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)
		sn_doc = frappe.get_doc("Serial No", serial_nos[0])

		# Delivery from first company
		dn = create_delivery_note(
			item_code="_Test Serialized Item With Series", qty=1, serial_no=[serial_nos[0]]
		)

		# Receipt in **second** company
		wh = create_warehouse("_Test Warehouse", company="_Test Company 1")
		pr = make_purchase_receipt(
			item_code="_Test Serialized Item With Series",
			qty=1,
			serial_no=[serial_nos[0]],
			company="_Test Company 1",
			warehouse=wh,
			cost_center="_Test Company 1 - _TC1",
		)

		# Delivery from second company
		dn_2 = create_delivery_note(
			item_code="_Test Serialized Item With Series",
			qty=1,
			serial_no=[serial_nos[0]],
			company="_Test Company 1",
			warehouse=wh,
			cost_center="_Test Company 1 - _TC1",
		)
		sn_doc.reload()

		self.assertEqual(sn_doc.warehouse, None)

		dn_2.cancel()
		sn_doc.reload()
		# Fallback on Purchase Receipt if Delivery is cancelled
		self.assertEqual(sn_doc.warehouse, wh)

		pr.cancel()
		sn_doc.reload()
		# Inactive in same company if Receipt cancelled
		self.assertEqual(sn_doc.warehouse, None)

		dn.cancel()
		sn_doc.reload()
		# Fallback on Purchase Receipt in FIRST company if
		# Delivery from FIRST company is cancelled
		self.assertEqual(sn_doc.warehouse, "_Test Warehouse - _TC")

	def test_correct_serial_no_incoming_rate(self):
		"""Check correct consumption rate based on serial no record."""
		item_code = "_Test Serialized Item"
		warehouse = "_Test Warehouse - _TC"
		serial_nos = ["LOWVALUATION", "HIGHVALUATION"]

		for serial_no in serial_nos:
			if not frappe.db.exists("Serial No", serial_no):
				frappe.get_doc(
					{
						"doctype": "Serial No",
						"item_code": item_code,
						"serial_no": serial_no,
						"company": "_Test Company",
					}
				).insert()

		make_stock_entry(
			item_code=item_code, to_warehouse=warehouse, qty=1, rate=42, serial_no=[serial_nos[0]]
		)
		make_stock_entry(
			item_code=item_code, to_warehouse=warehouse, qty=1, rate=113, serial_no=[serial_nos[1]]
		)

		out = create_delivery_note(item_code=item_code, qty=1, serial_no=[serial_nos[0]], do_not_submit=True)

		bundle = out.items[0].serial_and_batch_bundle
		doc = frappe.get_doc("Serial and Batch Bundle", bundle)
		doc.entries[0].serial_no = serial_nos[1]
		doc.save()

		out.save()
		out.submit()

		value_diff = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": out.name, "voucher_type": "Delivery Note"},
			"stock_value_difference",
		)
		self.assertEqual(value_diff, -113)

	def test_serial_no_series_with_fieldname(self):
		item_code = make_item(
			"_Test Serial Item Fieldname Series",
			{"has_serial_no": 1, "serial_no_series": "SNF-.{reference_name}.-.#####"},
		).name
		pr = make_purchase_receipt(item_code=item_code, qty=2)

		serial_nos = frappe.get_all(
			"Serial No", {"item_code": item_code}, pluck="serial_no", order_by="serial_no"
		)
		self.assertEqual(serial_nos, [f"SNF-{pr.name}-00001", f"SNF-{pr.name}-00002"])

	def test_serial_auto_fetch_checks_warehouse_permission(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission, remove_user_permission

		item_code = make_item(properties={"has_serial_no": 1, "is_stock_item": 1}).name
		for serial_no, warehouse in (
			(f"{item_code}-001", "_Test Warehouse - _TC"),
			(f"{item_code}-002", "_Test Warehouse 1 - _TC"),
		):
			serial = frappe.get_doc(
				{
					"doctype": "Serial No",
					"serial_no": serial_no,
					"item_code": item_code,
					"company": "_Test Company",
				}
			).insert()
			serial.db_set("warehouse", warehouse)

		stock_user = create_user("test_serial_fetch_stock_user@example.com", "Stock User").name
		add_user_permission("Warehouse", "_Test Warehouse - _TC", stock_user)
		self.addCleanup(remove_user_permission, "Warehouse", "_Test Warehouse - _TC", stock_user)
		projects_user = create_user("test_serial_fetch_projects_user@example.com", "Projects User").name

		with self.set_user(stock_user):
			self.assertEqual(
				auto_fetch_serial_number(5, item_code, "_Test Warehouse - _TC"), [f"{item_code}-001"]
			)
			self.assertRaises(
				frappe.PermissionError, auto_fetch_serial_number, 5, item_code, "_Test Warehouse 1 - _TC"
			)

		with self.set_user(projects_user):
			self.assertRaises(
				frappe.PermissionError, auto_fetch_serial_number, 5, item_code, "_Test Warehouse - _TC"
			)

	def test_auto_fetch(self):
		item_code = make_item(
			properties={
				"has_serial_no": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"serial_no_series": "TEST.#######",
			}
		).name
		warehouse = "_Test Warehouse - _TC"

		in1 = make_stock_entry(item_code=item_code, to_warehouse=warehouse, qty=5)
		in2 = make_stock_entry(item_code=item_code, to_warehouse=warehouse, qty=5)

		in1.reload()
		in2.reload()

		batch1 = get_batch_from_bundle(in1.items[0].serial_and_batch_bundle)
		batch2 = get_batch_from_bundle(in2.items[0].serial_and_batch_bundle)

		batch_wise_serials = {
			batch1: get_serial_nos_from_bundle(in1.items[0].serial_and_batch_bundle),
			batch2: get_serial_nos_from_bundle(in2.items[0].serial_and_batch_bundle),
		}

		# Test FIFO
		first_fetch = get_auto_serial_nos(
			_dict(
				{
					"qty": 5,
					"item_code": item_code,
					"warehouse": warehouse,
				}
			)
		)

		self.assertEqual(first_fetch, batch_wise_serials[batch1])

		# partial FIFO
		partial_fetch = get_auto_serial_nos(
			_dict(
				{
					"qty": 2,
					"item_code": item_code,
					"warehouse": warehouse,
				}
			)
		)

		self.assertTrue(
			set(partial_fetch).issubset(set(first_fetch)),
			msg=f"{partial_fetch} should be subset of {first_fetch}",
		)

		# exclusion
		remaining = get_auto_serial_nos(
			_dict(
				{
					"qty": 3,
					"item_code": item_code,
					"warehouse": warehouse,
					"ignore_serial_nos": partial_fetch,
				}
			)
		)

		self.assertEqual(sorted(remaining + partial_fetch), first_fetch)

		# batchwise
		for batch, expected_serials in batch_wise_serials.items():
			fetched_sr = get_auto_serial_nos(
				_dict({"qty": 5, "item_code": item_code, "warehouse": warehouse, "batches": [batch]})
			)

			self.assertEqual(fetched_sr, sorted(expected_serials))

		# non existing warehouse
		self.assertFalse(
			get_auto_serial_nos(
				_dict({"qty": 10, "item_code": item_code, "warehouse": "Non Existing Warehouse"})
			)
		)

		# multi batch
		all_serials = [sr for sr_list in batch_wise_serials.values() for sr in sr_list]
		fetched_serials = get_auto_serial_nos(
			_dict(
				{
					"qty": 10,
					"item_code": item_code,
					"warehouse": warehouse,
					"batches": list(batch_wise_serials.keys()),
				}
			)
		)
		self.assertEqual(sorted(all_serials), fetched_serials)

		# expiry date
		frappe.db.set_value("Batch", batch1, "expiry_date", "1980-01-01")
		non_expired_serials = get_auto_serial_nos(
			_dict({"qty": 5, "item_code": item_code, "warehouse": warehouse, "batches": [batch1]})
		)

		self.assertEqual(non_expired_serials, [])

<<<<<<< HEAD
	@ERPNextTestSuite.change_settings("POS Settings", {"invoice_type": "POS Invoice"})
	def test_pos_screen_reservation_lookup_requires_pos_invoice_and_warehouse_permission(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission, remove_user_permission
=======
	def test_backdated_auto_fetch_skips_serial_nos_out_of_stock_then(self):
		from erpnext.stock.serial_batch_bundle.availability import serial_nos

		item_code = make_item(properties={"has_serial_no": 1, "serial_no_series": "TBAF.#####"}).name
		warehouse, other_warehouse = "_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"

		first = make_stock_entry(
			item_code=item_code, to_warehouse=warehouse, qty=2, posting_date=add_days(nowdate(), -10)
		)
		second = make_stock_entry(
			item_code=item_code, to_warehouse=warehouse, qty=2, posting_date=add_days(nowdate(), -9)
		)
		moved = get_serial_nos_from_bundle(first.items[0].serial_and_batch_bundle)
		for from_wh, to_wh, days in ((warehouse, other_warehouse, -8), (other_warehouse, warehouse, -6)):
			make_stock_entry(
				item_code=item_code,
				from_warehouse=from_wh,
				to_warehouse=to_wh,
				qty=2,
				serial_no=moved,
				posting_date=add_days(nowdate(), days),
			)

		kwargs = _dict(
			{
				"qty": 2,
				"item_code": item_code,
				"warehouse": warehouse,
				"posting_date": add_days(nowdate(), -7),
				"posting_time": "23:59:59",
			}
		)
		with patch.object(serial_nos, "MIN_PAGE_LENGTH", 1):
			fetched = get_auto_serial_nos(kwargs)

		self.assertEqual(fetched, sorted(get_serial_nos_from_bundle(second.items[0].serial_and_batch_bundle)))

	def test_update_maintenance_status_expires_past_warranty(self):
		"""update_maintenance_status() must pick up the past-warranty Serial No via or_filters and flip it Out of Warranty."""
		item_code = "_Test Serialized Item"
		past_date = add_days(nowdate(), -10)
		future_date = add_days(nowdate(), 10)
>>>>>>> 6fb5a85 (test: backdated auto-pick skips serial nos out of stock then)

		from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import (
			make_closing_entry_from_opening,
		)
		from erpnext.accounts.doctype.pos_closing_entry.test_pos_closing_entry import init_user_and_profile
		from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
		from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry

		pos_user, pos_profile = init_user_and_profile()
		self.addCleanup(frappe.set_user, "Administrator")
		opening_entry = create_opening_entry(pos_profile, pos_user.name)
		frappe.set_user("Administrator")
		item_code = make_item(properties={"has_serial_no": 1, "is_stock_item": 1}).name
		serial_no = f"{item_code}-POS-001"
		frappe.get_doc(
			{
				"doctype": "Serial No",
				"serial_no": serial_no,
				"item_code": item_code,
				"company": "_Test Company",
			}
		).insert()
		make_stock_entry(
			item_code=item_code, target="_Test Warehouse - _TC", qty=1, basic_rate=100, serial_no=[serial_no]
		)
		pos_invoice = create_pos_invoice(
			item=item_code,
			qty=1,
			rate=100,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			pos_profile=pos_profile.name,
			do_not_save=1,
		)
		pos_invoice.append("payments", {"mode_of_payment": "Cash", "amount": 100, "default": 1})
		pos_invoice.submit()

		accounts_user = create_user("test_pos_reserved_accounts_user@example.com", "Accounts User").name
		add_user_permission("Warehouse", "_Test Warehouse - _TC", accounts_user)
		self.addCleanup(remove_user_permission, "Warehouse", "_Test Warehouse - _TC", accounts_user)
		projects_user = create_user("test_pos_reserved_projects_user@example.com", "Projects User").name

		def get_reserved(warehouse):
			return get_pos_reserved_serial_nos({"item_code": item_code, "warehouse": warehouse})

		with self.set_user(accounts_user):
			self.assertEqual(get_reserved("_Test Warehouse - _TC"), [serial_no])
			self.assertRaises(frappe.PermissionError, get_reserved, "_Test Warehouse 1 - _TC")

		with self.set_user(projects_user):
			self.assertRaises(frappe.PermissionError, get_reserved, "_Test Warehouse - _TC")

		make_closing_entry_from_opening(opening_entry).submit()


def get_auto_serial_nos(kwargs):
	from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
		get_available_serial_nos,
	)

	serial_nos = get_available_serial_nos(kwargs)
	return sorted([d.serial_no for d in serial_nos])
