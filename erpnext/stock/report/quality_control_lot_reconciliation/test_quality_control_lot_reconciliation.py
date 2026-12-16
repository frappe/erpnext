# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe

from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.report.quality_control_lot_reconciliation.quality_control_lot_reconciliation import (
	execute,
)
from erpnext.stock.services.test_quality_quarantine import (
	make_qc_store,
	make_qc_warehouse,
	make_quarantine_item,
	quality_control_lots_for,
	submit_inspection_for_lot,
)
from erpnext.stock.services.test_quality_warehouse import make_warehouse
from erpnext.tests.utils import ERPNextTestSuite


class TestQualityControlLotReconciliation(ERPNextTestSuite):
	def test_balanced_quarantine_reconciles_and_tampering_is_flagged(self):
		qc = make_qc_warehouse("_Test QC Recon WH")
		item = make_quarantine_item(make_qc_store(qc))
		se = make_stock_entry(
			item_code=item, qty=8, to_warehouse=make_qc_store(qc), purpose="Material Receipt", rate=100
		)
		lot = quality_control_lots_for(se.name)[0].name

		def row():
			_columns, data = execute({"warehouse": qc})
			matches = [d for d in data if d["item_code"] == item]
			return matches[0] if matches else None

		# controlled flows keep the ledger and the lots in lockstep
		balanced = row()
		self.assertEqual(balanced["ledger_qty"], 8)
		self.assertEqual(balanced["pending_qty"], 8)
		self.assertEqual(balanced["difference"], 0)

		# drift that bypasses the application layer is surfaced
		frappe.db.set_value("Quality Control Lot", lot, "pending_qty", 5, update_modified=False)
		tampered = row()
		self.assertEqual(tampered["difference"], 3)

	def test_rejected_stock_moved_to_a_rejected_warehouse_reconciles(self):
		from erpnext.stock.services.quality_release import make_rejected_stock_transfer_for_lot

		if not frappe.db.exists("Warehouse Type", "Rejected"):
			frappe.get_doc({"doctype": "Warehouse Type", "name": "Rejected"}).insert(ignore_permissions=True)
		qc = make_qc_warehouse("_Test QC Recon Disposal WH")
		store = make_qc_store(qc)
		rejected_warehouse = make_warehouse("_Test QC Recon Rejects", warehouse_type="Rejected")
		item = make_quarantine_item(store)
		se = make_stock_entry(
			item_code=item, qty=10, to_warehouse=store, purpose="Material Receipt", rate=100
		)
		lot = quality_control_lots_for(se.name)[0].name
		submit_inspection_for_lot(lot, status="Rejected")

		disposal = make_rejected_stock_transfer_for_lot(lot)
		disposal.items[0].t_warehouse = rejected_warehouse
		disposal.insert()
		disposal.submit()

		_columns, data = execute({"warehouse": qc})
		row = next(d for d in data if d["item_code"] == item)
		self.assertEqual(row["disposed_qty"], 10)
		self.assertEqual(row["difference"], 0)
