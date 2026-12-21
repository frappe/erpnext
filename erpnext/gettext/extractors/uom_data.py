import json


def extract(fileobj, *args, **kwargs):
	"""
	Extract UOM and UOM Category names from a JSON file with standard UOM data. To be used by the Babel extractor.

	:param fileobj: the file-like object the messages should be extracted from
	:rtype: `iterator`
	"""
	uom_list = json.load(fileobj)

	if not isinstance(uom_list, list):
		return

	for uom_data in uom_list:
		yield None, "_", uom_data.get("uom_name"), ["Name of a UOM"]

	categories = {uom_data["category"] for uom_data in uom_list if uom_data.get("category")}
	for category in sorted(categories):
		yield None, "_", category, ["Name of a UOM Category"]
