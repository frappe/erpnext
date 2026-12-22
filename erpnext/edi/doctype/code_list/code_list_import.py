import json
from html import unescape
from urllib.parse import urlsplit

import frappe
from frappe import _
from frappe.core.doctype.file.utils import get_safe_file_name
from frappe.utils import escape_html
from frappe.utils.file_manager import save_file
from lxml import etree

from erpnext.edi.doctype.code_list.code_list import get_required_text

GENERICODE_FETCH_TIMEOUT = 15
LOCAL_FILE_PREFIXES = ("/files/", "/private/files/")
DEFAULT_FILE_NAME = "genericode.xml"


class RemoteGenericodeUrlNotAllowedError(Exception):
	pass


class CodeListSelectionMismatchError(Exception):
	pass


@frappe.whitelist(methods=["POST"])
def import_genericode():
	# check before save(), which only runs after the XML is fetched and parsed; denies exactly who save() would, sooner
	frappe.has_permission("Code List", "create", throw=True)

	try:
		content, file_name = get_uploaded_genericode_file()

		return import_genericode_content(
			doctype="Code List",
			docname=frappe.form_dict.docname,
			content=content,
			file_name=file_name,
		)
	except RemoteGenericodeUrlNotAllowedError:
		frappe.throw(
			_("Importing Code Lists from remote URLs is not allowed."),
			title=_("Invalid Upload"),
		)
	except CodeListSelectionMismatchError:
		frappe.throw(_("The uploaded file does not match the selected Code List."))
	except etree.XMLSyntaxError:
		frappe.throw(
			_("The uploaded file could not be parsed as a genericode XML document."),
			title=_("Parsing Error"),
		)


def import_genericode_from_url(
	url: str,
	doctype: str = "Code List",
	docname: str | None = None,
):
	"""Import a Code List from a trusted backend URL."""
	content = fetch_genericode_from_url(url)
	file_name = urlsplit(url).path.rsplit("/", 1)[-1] or DEFAULT_FILE_NAME

	return import_genericode_content(
		doctype=doctype,
		docname=docname,
		content=content,
		file_name=file_name,
	)


def get_uploaded_genericode_file() -> tuple[bytes, str | None]:
	uploaded_data = frappe.local.uploaded_file
	file_name = frappe.local.uploaded_filename
	if uploaded_data and file_name:
		return uploaded_data, file_name

	file_url = frappe.local.uploaded_file_url
	if not file_url:
		raise frappe.ValidationError(_("No file uploaded or URL provided."))

	if not is_local_file_url(file_url):
		raise RemoteGenericodeUrlNotAllowedError

	file_doc = frappe.get_doc("File", {"file_url": file_url})
	file_doc.check_permission("read")
	return file_doc.get_content(encodings=()), file_name


def is_local_file_url(file_url: str | None) -> bool:
	if not file_url:
		return False

	parsed = urlsplit(file_url.strip())
	return not parsed.scheme and not parsed.netloc and parsed.path.startswith(LOCAL_FILE_PREFIXES)


def fetch_genericode_from_url(url: str) -> bytes:
	import requests

	response = requests.get(url, timeout=GENERICODE_FETCH_TIMEOUT)
	response.raise_for_status()
	return response.content


def import_genericode_content(
	doctype: str,
	docname: str | None,
	content: bytes,
	file_name: str | None,
):
	root = parse_genericode_content(content)

	# Extract the name (CanonicalVersionUri) from the parsed XML
	name = get_required_text(root, ".//CanonicalVersionUri")
	docname = docname or name

	if frappe.db.exists(doctype, docname):
		code_list = frappe.get_doc(doctype, docname)
		if code_list.name != name:
			raise CodeListSelectionMismatchError
	else:
		# Create a new Code List document with the extracted name
		code_list = frappe.new_doc(doctype)
		code_list.name = name

	code_list.from_genericode(root)
	code_list.save()

	file_doc = save_file(
		fname=get_safe_file_name(file_name or "").lstrip(".") or DEFAULT_FILE_NAME,
		content=content,
		dt=doctype,
		dn=code_list.name,
		is_private=1,
	)

	# Get available columns and example values
	columns, example_values, filterable_columns = get_genericode_columns_and_examples(root)

	return {
		"code_list": code_list.name,
		"code_list_title": code_list.title,
		"file": file_doc.name,
		"columns": columns,
		"example_values": example_values,
		"filterable_columns": filterable_columns,
	}


def parse_genericode_content(content: bytes):
	parser = etree.XMLParser(
		remove_blank_text=True,
		resolve_entities=False,
		load_dtd=False,
		no_network=True,
	)
	return etree.fromstring(content, parser=parser)


@frappe.whitelist(methods=["POST"])
def process_genericode_import(
	code_list_name: str,
	file_name: str,
	code_column: str,
	title_column: str | None = None,
	description_column: str | None = None,
	filters: str | dict | None = None,
):
	from erpnext.edi.doctype.common_code.common_code import import_genericode

	# Same reasoning as above: common_code.save() enforces this per document, but only after the
	# file has been read and its XML parsed and queried.
	frappe.has_permission("Common Code", "create", throw=True)
	frappe.has_permission("Code List", doc=code_list_name, throw=True)

	# the dialog gets column ids and values HTML-escaped, match them against the raw file
	column_map = {
		"code": unescape(code_column),
		"title": unescape(title_column) if title_column else None,
		"description": unescape(description_column) if description_column else None,
	}
	filters = {
		unescape(column): unescape(str(value)) for column, value in frappe.parse_json(filters or {}).items()
	}

	return import_genericode(code_list_name, file_name, column_map, filters)


def get_genericode_columns_and_examples(root):
	columns = []
	example_values = {}
	filterable_columns = {}

	# Get column names
	for column in root.findall(".//Column"):
		column_id = escape_html(column.get("Id"))
		columns.append(column_id)
		example_values[column_id] = []
		filterable_columns[column_id] = set()

	# Get all values and count unique occurrences
	for row in root.findall(".//SimpleCodeList/Row"):
		for value in row.findall("Value"):
			column_id = escape_html(value.get("ColumnRef"))
			if column_id not in columns:
				# Handle undeclared column
				columns.append(column_id)
				example_values[column_id] = []
				filterable_columns[column_id] = set()

			simple_value = value.find("./SimpleValue")
			if simple_value is None:
				continue

			filterable_columns[column_id].add(escape_html(simple_value.text))

	# Get example values (up to 3) and filter columns with cardinality <= 5
	for row in root.findall(".//SimpleCodeList/Row")[:3]:
		for value in row.findall("Value"):
			column_id = value.get("ColumnRef")
			simple_value = value.find("./SimpleValue")
			if simple_value is None:
				continue

			example_values[column_id].append(escape_html(simple_value.text))

	filterable_columns = {k: list(v) for k, v in filterable_columns.items() if len(v) <= 5}

	return columns, example_values, filterable_columns
