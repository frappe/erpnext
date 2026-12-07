from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_datetime


class WorkSightDailyTimesheet(Document):
	def validate(self) -> None:
		for fieldname, label in (
			("scheduled_minutes", "Scheduled Minutes"),
			("inside_minutes", "Inside Minutes"),
			("away_minutes", "Away Minutes"),
			("times_away", "Times Away"),
			("span_minutes", "Span Minutes"),
			("late_by_minutes", "Late By Minutes"),
		):
			val = getattr(self, fieldname, None)
			if val is not None and cint(val) < 0:
				frappe.throw(_("{0} cannot be negative.").format(label))

		if getattr(self, "check_in", None) and getattr(self, "last_seen", None):
			if get_datetime(self.last_seen) < get_datetime(self.check_in):
				frappe.throw(_("Last Seen cannot be earlier than First Check-In."))

		inside_min = cint(getattr(self, "inside_minutes", 0))
		away_min = cint(getattr(self, "away_minutes", 0))
		span_min = cint(getattr(self, "span_minutes", 0))

		if inside_min > span_min:
			frappe.throw(_("Inside Minutes ({0}) cannot exceed Span Minutes ({1}).").format(inside_min, span_min))
		if (inside_min + away_min) > span_min:
			frappe.throw(
				_("Inside Minutes ({0}) + Away Minutes ({1}) cannot exceed Span Minutes ({2}).").format(
					inside_min, away_min, span_min
				)
			)

		self.inside_hours = round(inside_min / 60.0, 2)
