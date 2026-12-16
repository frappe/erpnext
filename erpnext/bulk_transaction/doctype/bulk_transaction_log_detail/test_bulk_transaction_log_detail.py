# Copyright (c) 2023, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.utilities.bulk_transaction import retry, transaction_processing

test_dependencies = ["Customer", "Item", "Warehouse"]


class TestBulkTransactionLogDetail(FrappeTestCase):
	def setUp(self):
		enqueue = patch("frappe.enqueue", side_effect=run_job_inline)
		enqueue.start()
		self.addCleanup(enqueue.stop)

	def test_retry_skips_sources_converted_by_a_later_run(self):
		order = make_sales_order(do_not_submit=True)
		make_invoices([order])
		order.submit()
		make_invoices([order])

		retry()

		self.assertEqual(len(get_invoices(order.name)), 1)
		failed_log = frappe.get_last_doc(
			"Bulk Transaction Log Detail", {"transaction_name": order.name, "retried": 1}
		)
		self.assertEqual(failed_log.transaction_status, "Failed")

	def test_job_result_is_sent_to_the_user(self):
		"""The job runs in a worker, so a plain msgprint would never reach the browser."""
		order = make_sales_order(do_not_submit=True)

		with patch("frappe.publish_realtime") as publish_realtime:
			make_invoices([order])

		messages = [
			call.kwargs["message"]["message"]
			for call in publish_realtime.call_args_list
			if call.kwargs.get("event") == "msgprint"
		]
		self.assertEqual(len(messages), 1)
		self.assertIn("failed", messages[0])


def make_invoices(orders: list, **kwargs) -> None:
	data = [{"name": order.name, **kwargs} for order in orders]
	transaction_processing(data, "Sales Order", "Sales Invoice")


def get_invoices(sales_order: str) -> list[str]:
	return frappe.get_all("Sales Invoice Item", {"sales_order": sales_order}, pluck="parent", distinct=True)


def run_job_inline(method, **kwargs) -> MagicMock:
	if callable(method):
		method(**kwargs)
	return MagicMock()
