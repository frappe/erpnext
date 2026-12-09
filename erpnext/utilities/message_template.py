import frappe
from frappe import _
from frappe.utils import escape_html
from frappe.utils.jinja import safe_render_flags, set_filters, validate_template
from frappe.utils.safe_exec import SafeDoc
from jinja2 import DebugUndefined, nodes
from jinja2.sandbox import ImmutableSandboxedEnvironment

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


def validate_message_template(template, source, jenv=None):
	if not template:
		return

	validate_template(template, restrict_globals=True)
	jenv = jenv or get_message_environment()
	for node in jenv.parse(template).find_all(nodes.Getattr):
		path = get_attribute_path(node)
		if path and path[0] == "frappe" and not has_global(jenv.globals, path):
			frappe.throw(_("{0} cannot be used in {1}").format(frappe.bold(".".join(path)), source))


def get_message_environment():
	# Message authors must not inherit the renderer's database or server capabilities, nor edit the context
	jenv = MessageEnvironment(undefined=DebugUndefined)
	set_filters(jenv)
	jenv.globals.update(
		_=frappe._,
		frappe=dict(
			format=format_message_value,
			format_value=format_message_value,
			format_date=frappe.utils.global_date_format,
			bold=frappe.bold,
			utils={name: getattr(frappe.utils, name) for name in MESSAGE_UTILS},
		),
	)
	return jenv


class MessageEnvironment(ImmutableSandboxedEnvironment):
	def getattr(self, obj, attribute):
		# contexts are dicts: `doc.items` must be the child table, not dict.items
		if isinstance(obj, dict) and attribute in obj:
			return obj[attribute]
		return super().getattr(obj, attribute)


class MessageDoc(SafeDoc):
	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		for rows in self.values():
			if isinstance(rows, list):
				for i, row in enumerate(rows):
					if isinstance(row, SafeDoc):
						rows[i] = MessageDoc(row)
						object.__setattr__(rows[i], "parent_doc", self)

	def get_formatted(self, fieldname, doc=None, *args, **kwargs):
		# a template-supplied `doc` would steer the currency lookup to any record
		return super().get_formatted(fieldname, None, *args, **kwargs)


def get_attribute_path(node):
	path = []
	while isinstance(node, nodes.Getattr):
		path.insert(0, node.attr)
		node = node.node

	return [node.name, *path] if isinstance(node, nodes.Name) else None


def has_global(jenv_globals, path):
	value = jenv_globals
	for name in path:
		# attributes of helpers are checked by the sandbox when rendering
		if not isinstance(value, dict):
			return True
		if name not in value:
			return False
		value = value[name]

	return True


def format_message_value(value, df=None, doc=None, currency=None, translated=False, format=None):
	# `doc` is dropped: resolving its currency would read the database unchecked
	return frappe.format_value(value, df=df, currency=currency, translated=translated, format=format)
