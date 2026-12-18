from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.tests.test_utils import StockTestMixin
from erpnext.tests.utils import ERPNextTestSuite, get_query_texts

WAREHOUSE = "_Test Warehouse - _TC"


def get_ledger_queries(queries, marker="`tabStock Ledger Entry`"):
	return [query for query in get_query_texts(queries) if marker in query]


class TestLedgerScale(ERPNextTestSuite, StockTestMixin):
	def test_last_transaction_lookup_reads_one_row_from_the_ledger_index(self):
		item = make_item().name
		make_stock_entry(item_code=item, target=WAREHOUSE, qty=1, rate=10)
		latest = make_stock_entry(item_code=item, target=WAREHOUSE, qty=1, rate=10)
		sle = frappe.get_last_doc("Stock Ledger Entry", filters={"voucher_no": latest.name})

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			self.assertEqual(sle.get_last_transaction_datetime(), sle.posting_datetime)

		(query,) = get_ledger_queries(queries)
		self.assertNotIn("MAX(", query.upper())
		self.assertIn("ORDER BY `posting_datetime` DESC LIMIT 1", query)

	def test_locking_future_check_stops_at_the_first_later_entry(self):
		from erpnext.controllers.stock_controller import future_sle_exists

		item = make_item().name
		for _ in range(3):
			make_stock_entry(item_code=item, target=WAREHOUSE, qty=1, rate=10)

		args = frappe._dict(
			voucher_type="Stock Entry",
			voucher_no="_Test Missing Entry",
			posting_date=add_days(today(), -1),
			posting_time="00:00:00",
		)
		sl_entries = [frappe._dict(item_code=item, warehouse=WAREHOUSE)]

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			self.assertTrue(future_sle_exists(args, sl_entries, for_update=True))

		(query,) = [query for query in get_ledger_queries(queries) if "FOR UPDATE" in query]
		self.assertNotIn("COUNT(", query.upper())
		self.assertIn("LIMIT 1 FOR UPDATE", query)
