frappe.provide("frappe.ui.form");

frappe.ui.form.SupplierQuickEntryForm = class SupplierQuickEntryForm extends (
	frappe.ui.form.ContactAddressQuickEntryForm
) {
	check_quick_entry_doc() {
		if (
			!this.doc &&
			this.after_insert &&
			Object.hasOwn(frappe.route_options ?? {}, "name_field") &&
			this.has_transporter_filter()
		) {
			this.from_transporter_link = true;
			frappe.route_options.is_transporter ??= 1;
		}
		super.check_quick_entry_doc();
	}

	has_transporter_filter() {
		const field = frappe._from_link?.field_obj;
		if (field?.get_options() !== this.doctype) return false;

		const filters = field.get_search_args("")?.filters;
		const is_enabled = (operator, value) =>
			(operator === "=" && [1, "1", true].includes(value)) ||
			(operator === "!=" && [0, "0", false].includes(value));

		if (Array.isArray(filters)) {
			return filters.some((filter) => {
				const [doctype, fieldname, operator, value] =
					filter.length === 3 ? [this.doctype, ...filter] : filter;
				return (
					doctype === this.doctype && fieldname === "is_transporter" && is_enabled(operator, value)
				);
			});
		}

		const filter = filters?.is_transporter;
		const [operator, value] = Array.isArray(filter) ? filter : ["=", filter];
		return is_enabled(operator, value);
	}

	get_field_default_value(field) {
		if (this.from_transporter_link && field.df.fieldname === "is_transporter") {
			return this.doc.is_transporter;
		}
		return super.get_field_default_value(field);
	}

	render_dialog() {
		if (this.from_transporter_link) {
			if (!this.docfields.some((df) => df.fieldname === "is_transporter")) {
				const field = this.meta.fields.find((df) => df.fieldname === "is_transporter");
				if (field) {
					this.docfields.push(field);
				}
			}

			const { $input, awesomplete } = frappe._from_link.field_obj;
			const close_dropdown = () => awesomplete?.close();
			$input.on("awesomplete-open", close_dropdown);
			close_dropdown();
			this.on("hidden", () => $input.off("awesomplete-open", close_dropdown));
		}
		super.render_dialog();
	}
};
