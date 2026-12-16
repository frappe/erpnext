"""Phone number handling. Tanzanian numbers go to +255 form; anything else is kept as written [R-069]."""
import re


def normalize(raw: str | None) -> tuple[str, bool]:
	"""Return (number, converted). `number` is +255XXXXXXXXX when it could be converted, else the text as written."""
	raw = (raw or "").strip()
	digits = re.sub(r"[\s\-().]", "", raw)
	if digits.startswith("+"):
		digits_only = digits[1:]
	elif digits.startswith("00"):
		digits_only = digits[2:]
	else:
		digits_only = digits
	if not digits_only.isdigit():
		return raw, False
	if digits_only.startswith("255") and len(digits_only) == 12:
		return "+" + digits_only, True
	if digits_only.startswith("0") and len(digits_only) == 10:
		return "+255" + digits_only[1:], True
	if len(digits_only) == 9 and digits_only[0] in "67":
		return "+255" + digits_only, True
	return raw, False


def provider_form(number: str) -> str:
	"""Provider wants 255XXXXXXXXX without '+'."""
	return re.sub(r"[^\d]", "", number)
