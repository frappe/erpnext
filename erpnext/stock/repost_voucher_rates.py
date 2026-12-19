import frappe
from frappe.utils import flt

STORED_RATE_PRECISION = 9
CHECK_BATCH_SIZE = 500
RATE_FIELDS = {
	"Stock Entry": ("Stock Entry Detail", "basic_rate"),
	"Delivery Note": ("Delivery Note Item", "incoming_rate"),
	"Sales Invoice": ("Sales Invoice Item", "incoming_rate"),
}


class StaleVoucherRates:
	def __init__(self, write_rate):
		self.write_rate = write_rate
		self.pending = []
		self.voucher_nos = set()

	@staticmethod
	def can_check(sle):
		if not (sle.actual_qty and sle.voucher_detail_no) or sle.voucher_type not in RATE_FIELDS:
			return False

		return sle.voucher_type != "Stock Entry" or flt(sle.actual_qty) < 0

	def add(self, sle):
		self.pending.append(frappe._dict(sle))
		self.voucher_nos.add(sle.voucher_no)
		if len(self.pending) >= CHECK_BATCH_SIZE:
			self.flush()

	def flush(self):
		pending, self.pending, self.voucher_nos = self.pending, [], set()
		if not pending:
			return

		stored_rates = self.get_stored_rates(pending)
		for sle in pending:
			stored_rate = stored_rates.get(get_rate_key(sle), stored_rates.get(get_packed_item_key(sle)))
			if stored_rate is None or flt(stored_rate, STORED_RATE_PRECISION) != flt(
				get_outgoing_rate(sle), STORED_RATE_PRECISION
			):
				self.write_rate(sle)

	def get_stored_rates(self, pending):
		stored_rates = {}
		for voucher_type, (child_doctype, rate_field) in RATE_FIELDS.items():
			names = list({sle.voucher_detail_no for sle in pending if sle.voucher_type == voucher_type})
			if not names:
				continue

			rows = frappe.get_all(
				child_doctype,
				filters={"name": ("in", names)},
				fields=["name", "item_code", f"{rate_field} as rate"],
			)
			stored_rates.update({(row.name, row.item_code): row.rate for row in rows})

		stored_rates.update(get_packed_item_rates(pending, stored_rates))
		return stored_rates


def get_packed_item_rates(pending, stored_rates):
	parent_rows = list(
		{
			sle.voucher_detail_no
			for sle in pending
			if sle.voucher_type != "Stock Entry" and get_rate_key(sle) not in stored_rates
		}
	)
	if not parent_rows:
		return {}

	rows = frappe.get_all(
		"Packed Item",
		filters={"parent_detail_docname": ("in", parent_rows)},
		fields=[
			"parent_detail_docname",
			"item_code",
			"warehouse",
			"serial_and_batch_bundle",
			"incoming_rate",
		],
	)
	return {
		(
			row.parent_detail_docname,
			row.item_code,
			row.serial_and_batch_bundle or row.warehouse,
		): row.incoming_rate
		for row in rows
	}


def get_rate_key(sle):
	return (sle.voucher_detail_no, sle.item_code)


def get_packed_item_key(sle):
	return (sle.voucher_detail_no, sle.item_code, sle.serial_and_batch_bundle or sle.warehouse)


def get_outgoing_rate(sle):
	return abs(flt(sle.stock_value_difference)) / abs(flt(sle.actual_qty))
