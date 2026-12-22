frappe.provide("erpnext.loyalty");

const SUMMARY_FIELDS = [
	"doctype",
	"name",
	"docstatus",
	"customer",
	"company",
	"posting_date",
	"loyalty_program",
	"conversion_rate",
	"party_account_currency",
	"grand_total",
	"base_grand_total",
	"rounded_total",
	"base_rounded_total",
	"total_advance",
	"write_off_amount",
	"redeem_loyalty_points",
	"loyalty_amount",
	"dont_create_loyalty_points",
	"is_opening",
	"is_return",
	"return_against",
];

erpnext.loyalty = {
	// shows the points of the document in the wrapper, with a Redeem Max button when on_redeem_max is given
	async render($wrapper, doc, on_redeem_max) {
		const request = ($wrapper.data("loyalty-request") || 0) + 1;
		$wrapper.data("loyalty-request", request);

		const summary = await this.get_summary(doc);
		// a newer document or total has been asked for meanwhile
		if ($wrapper.data("loyalty-request") !== request) return;

		const lines = this.get_lines(summary, doc);
		$wrapper.html(lines.map((line) => `<div>${line}</div>`).join("")).toggle(!!lines.length);

		if (on_redeem_max && summary.max_points) {
			$(`<button class="btn btn-default btn-xs mt-2">${__("Redeem Max")}</button>`)
				.appendTo($wrapper)
				.on("click", () => on_redeem_max(summary));
		}
		return summary;
	},

	async get_summary(doc) {
		if (!doc.customer || !doc.company) return {};

		const args = Object.fromEntries(SUMMARY_FIELDS.map((field) => [field, doc[field]]));
		args.items = (doc.items || []).map(({ sales_order }) => ({ sales_order }));
		const { message } = await frappe.call({
			method: "erpnext.accounts.doctype.sales_invoice.services.loyalty_summary.get_loyalty_summary",
			args: { doc: args },
		});
		return message || {};
	},

	get_lines(summary, doc) {
		const number = (value) => format_number(value, null, 0);
		if (summary.taken_back !== undefined) {
			return [
				[
					__("Takes back {0} points", [number(summary.taken_back)]),
					__("restores {0} points", [number(summary.restored)]),
					__("refund {0}", [format_currency(summary.refund, doc.currency)]),
				].join(" · "),
			];
		}
		if (summary.points === undefined) return [];

		const company_currency = this.get_company_currency(doc);
		const balance = [
			__("{0} points ({1})", [
				number(summary.points),
				format_currency(summary.value, company_currency),
			]),
		];
		if (summary.expiry_date) {
			balance.push(
				__("{0} expire on {1}", [
					number(summary.expiring_points),
					frappe.datetime.str_to_user(summary.expiry_date),
				])
			);
		}
		if (summary.tier) balance.push(frappe.utils.escape_html(summary.tier));

		return [balance.join(" · "), __("This sale earns {0} points", [number(summary.points_to_earn)])];
	},

	show_on_form(frm) {
		// the POS page keeps its own form hidden and shows the points itself
		if (frappe.get_route()[0] !== "Form") return;

		let $wrapper = frm.layout.wrapper.find(".loyalty-summary");
		if (!$wrapper.length) {
			$wrapper = $('<div class="loyalty-summary form-message border-bottom"></div>').prependTo(
				frm.layout.wrapper
			);
			$wrapper.hide();
		}

		const redeem_max =
			frm.doc.docstatus === 0 &&
			!frm.doc.is_return &&
			((summary) => {
				frm.redemption_conversion_factor = summary.conversion_factor;
				frm.set_value("redeem_loyalty_points", 1).then(() =>
					frm.set_value("loyalty_points", summary.max_points)
				);
			});
		this.render($wrapper, frm.doc, redeem_max);
	},

	get_company_currency(doc) {
		return frappe.get_doc(":Company", doc.company)?.default_currency;
	},

	// in company currency, the currency that points are valued in
	get_amount_payable_by_points(doc) {
		const conversion_rate = flt(doc.conversion_rate) || 1;
		const total = flt(doc.base_rounded_total) || flt(doc.base_grand_total);
		const advance_rate =
			doc.party_account_currency && doc.party_account_currency !== this.get_company_currency(doc)
				? conversion_rate
				: 1;
		return flt(
			total - flt(doc.total_advance) * advance_rate - flt(doc.write_off_amount) * conversion_rate,
			precision("base_grand_total", doc)
		);
	},

	get_whole_points(amount, conversion_factor, amount_precision) {
		if (!(amount > 0 && conversion_factor > 0)) return 0;

		const points = cint(amount / conversion_factor);
		// the division can fall just short of a whole point, e.g. 0.30 / 0.10
		const next_amount = flt((points + 1) * conversion_factor, amount_precision);
		return next_amount <= flt(amount, amount_precision) ? points + 1 : points;
	},
};

erpnext.loyalty.show_on_form_later = frappe.utils.debounce((frm) => erpnext.loyalty.show_on_form(frm), 300);
