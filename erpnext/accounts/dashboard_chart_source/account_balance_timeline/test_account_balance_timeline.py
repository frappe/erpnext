# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from unittest.mock import patch

import frappe

from erpnext.accounts.dashboard_chart_source.account_balance_timeline.account_balance_timeline import get
from erpnext.tests.utils import ERPNextTestSuite


class TestAccountBalanceTimeline(ERPNextTestSuite):
	def get_points(self, timespan, time_interval):
		filters = {"company": "_Test Company", "account": "Debtors - _TC"}
		chart = {
			"timespan": timespan,
			"time_interval": time_interval,
			"filters_json": frappe.as_json(filters),
		}
		with patch(
			"erpnext.accounts.dashboard_chart_source.account_balance_timeline.account_balance_timeline.nowdate",
			return_value="2026-06-15",
		):
			return get(chart=chart, filters=filters, no_cache=1)["labels"]

	def test_every_interval_plots_the_whole_timespan(self):
		# one point per day from 2026-05-15 to 2026-06-15
		self.assertEqual(len(self.get_points("Last Month", "Daily")), 32)
		# the year ends of 2025 and 2026
		self.assertEqual(len(self.get_points("Last Year", "Yearly")), 2)
		# a point per week over about thirteen weeks
		self.assertGreaterEqual(len(self.get_points("Last Quarter", "Weekly")), 13)
		# the intervals that already plotted the timespan are unchanged
		self.assertEqual(len(self.get_points("Last Quarter", "Monthly")), 4)
