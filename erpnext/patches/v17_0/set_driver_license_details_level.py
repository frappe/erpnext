import frappe
from frappe.utils import cint

DOCTYPE = "Driver"
PTYPES = (
	"select",
	"read",
	"write",
	"create",
	"delete",
	"submit",
	"cancel",
	"amend",
	"report",
	"export",
	"import",
	"share",
	"print",
	"email",
)


def execute():
	rules = frappe.get_all("Custom DocPerm", filters={"parent": DOCTYPE}, fields=["*"])
	if not rules:
		return

	if site_uses_level_one(rules):
		print(
			"Driver: contact and license details are now at level 1. This site already uses level 1 on "
			"Driver, so give it to the roles that should see them in Role Permission Manager."
		)
		return

	readers = {}
	for rule in rules:
		if not cint(rule.read) or not frappe.db.exists("Role", rule.role):
			continue
		reader = readers.setdefault(rule.role, {"write": 0, "is_app_disabled": 1})
		reader["write"] = reader["write"] or cint(rule.write)
		reader["is_app_disabled"] = reader["is_app_disabled"] and cint(rule.get("is_app_disabled"))

	for role, reader in readers.items():
		add_level_one_rule(role, reader)

	frappe.clear_cache(doctype=DOCTYPE)


def site_uses_level_one(rules):
	if any(cint(rule.permlevel) for rule in rules):
		return True

	if frappe.db.exists("Custom Field", {"dt": DOCTYPE, "permlevel": (">", 0)}):
		return True

	return frappe.db.exists(
		"Property Setter",
		{"doc_type": DOCTYPE, "property": "permlevel", "value": ("not in", ("0", ""))},
	)


def add_level_one_rule(role, reader):
	row = frappe.new_doc("Custom DocPerm")
	row.update(
		{
			"parent": DOCTYPE,
			"parenttype": "DocType",
			"parentfield": "permissions",
			"role": role,
			"permlevel": 1,
			"if_owner": 0,
			**dict.fromkeys(PTYPES, 0),
			"read": 1,
			"write": reader["write"],
		}
	)
	if frappe.db.has_column("Custom DocPerm", "is_app_disabled"):
		row.is_app_disabled = reader["is_app_disabled"]

	row.insert(ignore_permissions=True)
