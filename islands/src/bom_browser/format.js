import { inject, provide } from "vue";

const FORMAT = Symbol("bom-browser-format");

/**
 * Number formatting for the BOM Browser. Amounts are in the company currency, which
 * `get_currency` reads from the latest payload. Desk prints amounts in its own number format, so
 * the host's formatter comes first; a host without one, such as a unit test, gets the browser's.
 */
export function createFormat(host, get_currency) {
	const locale = host.locale || undefined;
	const quantity = new Intl.NumberFormat(locale, { maximumFractionDigits: 3 });
	const currency_field = { fieldtype: "Currency", options: "currency" };

	const money = (value, precision) => {
		const currency = get_currency();
		if (host.format) {
			return host.format(value || 0, { ...currency_field, precision }, { currency });
		}
		return new Intl.NumberFormat(locale, {
			style: "currency",
			currency: currency || "USD",
			maximumFractionDigits: precision ?? 2,
		}).format(value || 0);
	};

	return {
		// 2.4, not 2.400: a BOM qty reads better without trailing zeros
		qty: (value) => quantity.format(Math.round((value || 0) * 1000) / 1000),
		// A total, rounded to the unit
		money: (value) => money(value, 0),
		// A rate, to the paisa or cent
		rate: (value) => money(value, 2),
	};
}

export const provideFormat = (format) => provide(FORMAT, format);
export const useFormat = () => inject(FORMAT);
