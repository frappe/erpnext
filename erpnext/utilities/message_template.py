import frappe
from frappe import _
from frappe.utils import escape_html
from frappe.utils.jinja import safe_render_flags, set_filters, validate_template
from jinja2 import DebugUndefined, nodes
from jinja2.sandbox import SandboxedEnvironment

from erpnext.setup.doctype.terms_and_conditions.terms_and_conditions import (
	format_terms_value,
	get_attribute_path,
	has_global,
)

MESSAGE_UTILS = (
	"cint",
	"cstr",
	"flt",
	"fmt_money",
	"formatdate",
	"format_date",
	"format_time",
	"format_datetime",
	"getdate",
	"get_datetime",
	"today",
	"nowdate",
	"add_days",
	"add_months",
	"add_years",
	"date_diff",
	"strip_html",
	"escape_html",
	"money_in_words",
)


def render_message_template(template, context, source):
	if not template:
		return ""

	try:
		with safe_render_flags():
			return get_message_environment().from_string(template).render(context)
	except Exception as e:
		# the error can echo template text, which must not reach the message as HTML
		frappe.throw(_("{0} could not be rendered: {1}").format(source, escape_html(str(e))))


def validate_message_template(template, source):
	if not template:
		return

	validate_template(template, restrict_globals=True)
	jenv = get_message_environment()
	for node in jenv.parse(template).find_all(nodes.Getattr):
		path = get_attribute_path(node)
		if path and path[0] == "frappe" and not has_global(jenv.globals, path):
			frappe.throw(_("{0} cannot be used in {1}").format(frappe.bold(".".join(path)), source))


def get_message_environment():
	# Message authors must not inherit the renderer's database or server capabilities.
	jenv = SandboxedEnvironment(undefined=DebugUndefined)
	set_filters(jenv)
	jenv.globals.update(
		_=frappe._,
		frappe=dict(
			format=format_terms_value,
			format_value=format_terms_value,
			format_date=frappe.utils.global_date_format,
			bold=frappe.bold,
			utils={name: getattr(frappe.utils, name) for name in MESSAGE_UTILS},
		),
	)
	return jenv
