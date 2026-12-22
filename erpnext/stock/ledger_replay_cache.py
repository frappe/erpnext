import frappe
from frappe.query_builder.functions import Count, Sum
from frappe.utils import flt

MAX_CACHED_REPLAYS = 8
FINGERPRINT_PRECISION = 6


class CachedReplay:
	"""A month replay with the last entry it applied and the count and sums of the rows it read."""

	def __init__(self, replay, opening):
		self.replay = replay
		self.opening = get_opening_key(opening)
		self.point = None
		self.last = None
		self.count, self.qty, self.value = 0, 0.0, 0.0

	def apply_all(self, entries):
		self.replay.apply_all(entries)
		for entry in entries:
			self.count += 1 + entry.get("correction_count", 0)
			self.qty += flt(entry.actual_qty)
			self.value += flt(entry.stock_value_difference)

		self.last = entries[-1]

	@property
	def fingerprint(self):
		return (self.count, flt(self.qty, FINGERPRINT_PRECISION), flt(self.value, FINGERPRINT_PRECISION))


class ReplayCache:
	"""Month replays kept for the current transaction, reused or continued by later lookups in the
	same month. A replay is reused only while the count and sums of the ledger rows before its
	point are unchanged, so any write to them drops it. A continued replay is taken out until it
	is put back."""

	def get(self, key, opening, point):
		cached = get_replays().get(key)
		if not cached or cached.opening != get_opening_key(opening):
			return None

		if cached.point != point and not is_after(point, cached.last):
			return None

		is_unchanged = get_fingerprint(key, cached.point) == cached.fingerprint
		if cached.point != point or not is_unchanged:
			get_replays().pop(key, None)

		return cached if is_unchanged else None

	def put(self, key, point, cached):
		if not cached.last:
			return

		replays = get_replays()
		if not replays:
			frappe.db.after_commit.add(clear_replays)
			frappe.db.after_rollback.add(clear_replays)

		replays.pop(key, None)
		if len(replays) >= MAX_CACHED_REPLAYS:
			replays.pop(next(iter(replays)))

		cached.point = frappe._dict(point)
		replays[key] = cached


def get_replays():
	if not hasattr(frappe.local, "ledger_replays"):
		frappe.local.ledger_replays = {}

	return frappe.local.ledger_replays


def clear_replays():
	frappe.local.ledger_replays = {}


def get_opening_key(opening):
	return (opening.qty, opening.value, frappe.as_json(opening.queue or [], indent=None))


def is_after(point, entry):
	"""Whether `point` comes strictly after `entry` without comparing names, whose order in Python
	can differ from the database collation."""
	if not point.creation:
		return point.posting_datetime > entry.posting_datetime

	return (point.posting_datetime, point.creation) > (entry.posting_datetime, entry.creation)


def get_fingerprint(key, point):
	"""Count and sums of the rows before `point`, correction rows included. Rows that share the
	point's time and creation all count, so a correction of the entry at the point counts too."""
	from erpnext.stock.ledger_balance import get_before_condition, get_ledger_query, get_point

	item_code, warehouse, _valuation_method, from_datetime = key
	if point.creation:
		point = get_point(point.posting_datetime, point.creation, inclusive=True)

	sle, query = get_ledger_query(item_code, warehouse)
	query = query.select(Count("*"), Sum(sle.actual_qty), Sum(sle.stock_value_difference)).where(
		get_before_condition(sle, point)
	)
	if from_datetime:
		query = query.where(sle.posting_datetime >= from_datetime)

	count, qty, value = query.run()[0]
	return (count, flt(qty, FINGERPRINT_PRECISION), flt(value, FINGERPRINT_PRECISION))
