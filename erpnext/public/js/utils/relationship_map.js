frappe.provide("erpnext.utils");

// Doctypes the map can be opened from, with their icons. Keep in sync with STAGES in
// erpnext/controllers/relationship_map.py
const STAGE_ICONS = {
	Quotation: "file-text",
	"Sales Order": "shopping-cart",
	"Material Request": "clipboard-list",
	"Request for Quotation": "file-search",
	"Supplier Quotation": "file-text",
	"Purchase Order": "shopping-cart",
	"Purchase Receipt": "package-check",
	"Purchase Invoice": "receipt",
	"Pick List": "list-checks",
	"Stock Entry": "package",
	"Delivery Note": "truck",
	"Sales Invoice": "receipt",
	"Payment Request": "hand-coins",
	"Payment Entry": "credit-card",
	"Journal Entry": "book-open",
};
const RETURN_ICON = "undo-2";

// Same colors as in the list views. Anything else is blue.
const STATUS_COLORS = {
	green: ["Paid", "Completed", "Closed", "Delivered", "Ordered", "Received", "Transferred", "Issued"],
	orange: [
		"Open",
		"Pending",
		"On Hold",
		"Unpaid",
		"Unpaid and Discounted",
		"To Bill",
		"To Deliver",
		"To Deliver and Bill",
		"To Receive",
		"To Receive and Bill",
	],
	yellow: [
		"Partially Ordered",
		"Partially Received",
		"Partially Transferred",
		"Partially Billed",
		"Partially Paid",
		"Partly Billed",
		"Partly Delivered",
		"Partly Paid",
		"Partly Paid and Discounted",
	],
	red: ["Draft", "Overdue", "Overdue and Discounted", "Stopped", "Failed"],
	gray: [
		"Cancelled",
		"Expired",
		"Lost",
		"To Pay",
		"Return",
		"Return Issued",
		"Credit Note Issued",
		"Debit Note Issued",
		"Internal Transfer",
	],
};

const CARD_WIDTH = 210;
const CARD_HEIGHT = 136;
const COLUMN_GAP = 70;
const ROW_GAP = 28;
const HEADER_HEIGHT = 92;
const PADDING = 24;
const MIN_ZOOM = 0.25;
const MAX_ZOOM = 1.5;
const READABLE_ZOOM = 0.7;
const DRAG_THRESHOLD = 4;

erpnext.utils.RelationshipMap = class RelationshipMap {
	constructor({ doctype, name }) {
		this.doctype = doctype;
		this.name = name;
		this.make_dialog();
		this.load();
	}

	make_dialog() {
		this.dialog = new frappe.ui.Dialog({
			title: __("Relationship Map: {0}", [this.name]),
			size: "extra-large",
		});
		this.dialog.$wrapper.addClass("relationship-map-dialog");
		this.dialog.$body.html(`
			<div class="relationship-map">
				<div class="relationship-map-toolbar">
					<label class="relationship-map-cancelled">
						<input type="checkbox">
						<span>${__("Show Cancelled")}</span>
					</label>
					<span class="relationship-map-notice text-muted small"></span>
					<div class="btn-group">
						${this.get_zoom_button("out", "zoom-out", __("Zoom Out"))}
						${this.get_zoom_button("fit", "maximize", __("Fit to Screen"))}
						${this.get_zoom_button("in", "zoom-in", __("Zoom In"))}
					</div>
				</div>
				<div class="relationship-map-viewport">
					<!-- inline, as the stylesheet is mirrored for right-to-left languages -->
					<div class="relationship-map-canvas" style="left: 0; transform-origin: 0 0;"></div>
				</div>
			</div>
		`);

		const $body = this.dialog.$body;
		this.$notice = $body.find(".relationship-map-notice");
		this.$viewport = $body.find(".relationship-map-viewport");
		this.$canvas = $body.find(".relationship-map-canvas");
		this.$show_cancelled = $body.find(".relationship-map-cancelled input");

		this.$show_cancelled.on("change", () => this.load());
		$body.find("[data-zoom]").on("click", (e) => {
			const action = e.currentTarget.dataset.zoom;
			if (action === "fit") this.fit();
			else this.zoom_by(action === "in" ? 1.25 : 0.8);
		});
		this.setup_pan_and_zoom();
		this.setup_highlight();
		this.setup_navigation();

		// sizes can only be measured once the dialog is visible
		this.dialog.$wrapper.on("shown.bs.modal", () => this.show_origin());
		this.dialog.$wrapper.on("hidden.bs.modal", () => this.dialog.$wrapper.remove());
		this.dialog.show();
	}

	get_zoom_button(action, icon, label) {
		return `<button type="button" class="btn btn-default btn-sm" data-zoom="${action}"
			title="${label}" aria-label="${label}">${frappe.utils.icon(icon, "sm")}</button>`;
	}

	async load() {
		// a slow response must not overwrite the one for a later toggle
		const request = (this.request = {});
		this.$notice.text(__("Loading..."));

		let map;
		try {
			const { message } = await frappe.call({
				method: "erpnext.controllers.relationship_map.get_relationship_map",
				type: "GET",
				args: {
					doctype: this.doctype,
					name: this.name,
					include_cancelled: this.$show_cancelled.prop("checked") ? 1 : 0,
				},
			});
			map = message;
		} catch {
			if (request === this.request) this.$notice.text(__("Could not load the linked documents"));
			return;
		}
		if (request !== this.request) return;

		this.map = map;
		this.render();
		this.show_origin();
	}

	render() {
		this.$notice.text(this.get_notice());
		this.set_layout();
		this.$canvas.css({ width: this.width, height: this.height });
		this.$canvas.html(
			this.get_links_html() +
				this.map.stages.map((stage, column) => this.get_stage_html(stage, column)).join("") +
				this.map.documents.map((doc, index) => this.get_card_html(doc, index)).join("")
		);
	}

	get_notice() {
		if (this.map.truncated) {
			return __("Too many linked documents. Only the closest {0} are shown.", [
				this.map.documents.length,
			]);
		}
		return this.map.documents.length === 1 ? __("No linked documents found") : "";
	}

	// --- layout ---

	set_layout() {
		const { stages, documents, links } = this.map;
		const neighbours = documents.map(() => []);
		for (const [source, target] of links) {
			neighbours[source].push(target);
			neighbours[target].push(source);
		}

		this.columns = stages.map(() => []);
		documents.forEach((doc, index) => {
			const column = stages.findIndex(
				(stage) => stage.doctype === doc.doctype && stage.is_return === doc.is_return
			);
			this.columns[column].push(index);
		});

		// Place each card level with the documents it was made from, or as close below as fits.
		this.positions = [];
		this.columns.forEach((indexes, column) => {
			const desired_top = (index) => {
				const tops = neighbours[index]
					.filter((neighbour) => this.positions[neighbour])
					.map((neighbour) => this.positions[neighbour].top);
				return tops.length ? Math.min(...tops) : HEADER_HEIGHT + PADDING;
			};
			const cards = indexes.map((index) => ({ index, top: desired_top(index) }));
			cards.sort((a, b) => a.top - b.top || a.index - b.index);

			let next_top = HEADER_HEIGHT + PADDING;
			for (const { index, top } of cards) {
				const card_top = Math.max(top, next_top);
				this.positions[index] = { column, top: card_top, left: this.get_left(column) };
				next_top = card_top + CARD_HEIGHT + ROW_GAP;
			}
		});

		this.width = this.get_left(stages.length) - COLUMN_GAP + PADDING;
		this.height = Math.max(...this.positions.map(({ top }) => top)) + CARD_HEIGHT + PADDING;
	}

	get_left(column) {
		return PADDING + column * (CARD_WIDTH + COLUMN_GAP);
	}

	get_link_path(source, target) {
		const from = this.positions[source];
		const to = this.positions[target];
		const from_y = from.top + CARD_HEIGHT / 2;
		const to_y = to.top + CARD_HEIGHT / 2;

		if (from.column === to.column) {
			const x = from.left + CARD_WIDTH;
			const bend = x + COLUMN_GAP * 0.6;
			return `M${x},${from_y} C${bend},${from_y} ${bend},${to_y} ${x},${to_y}`;
		}

		// Documents can also be made in reverse order, like a delivery note from an invoice.
		const step = from.column < to.column ? 1 : -1;
		const exit = step > 0 ? CARD_WIDTH : 0;
		const entry = CARD_WIDTH - exit;

		let x = from.left + exit;
		let y = from_y;
		let path = `M${x},${y}`;
		const curve_to = (next_x, next_y) => {
			const middle = (x + next_x) / 2;
			path += ` C${middle},${y} ${middle},${next_y} ${next_x},${next_y}`;
			[x, y] = [next_x, next_y];
		};

		const crossed = [];
		for (let column = from.column + step; column !== to.column; column += step) crossed.push(column);
		const lane = this.get_lane(crossed, source, to_y);
		for (const column of crossed) {
			const left = this.get_left(column);
			curve_to(left + entry, lane);
			x = left + exit;
			path += ` L${x},${y}`;
		}
		curve_to(to.left + entry, to_y);
		return path;
	}

	// The height closest to `y` where a line can cross the columns without running behind a card.
	get_lane(columns, source, y) {
		const tops = columns.flatMap((column) =>
			this.columns[column].map((index) => this.positions[index].top)
		);
		const is_free = (value) => tops.every((top) => value < top - 4 || value > top + CARD_HEIGHT + 4);
		if (is_free(y)) return y;

		// keep the lines of different documents apart
		const offset = ((source % 3) - 1) * 7;
		return tops
			.flatMap((top) => [top - ROW_GAP / 2, top + CARD_HEIGHT + ROW_GAP / 2])
			.map((value) => value + offset)
			.filter(is_free)
			.reduce((best, value) => (Math.abs(value - y) < Math.abs(best - y) ? value : best));
	}

	// --- markup ---

	get_links_html() {
		const paths = this.map.links
			.map(
				([source, target]) =>
					`<path d="${this.get_link_path(source, target)}" data-source="${source}"
						data-target="${target}" marker-end="url(#relationship-map-arrow)"></path>`
			)
			.join("");
		return `
			<svg class="relationship-map-links" style="left: 0;" width="${this.width}" height="${this.height}" aria-hidden="true">
				<defs>
					<marker id="relationship-map-arrow" viewBox="0 0 8 8" refX="8" refY="4"
						markerWidth="9" markerHeight="9" markerUnits="userSpaceOnUse" orient="auto">
						<path d="M0,0 L8,4 L0,8 z"></path>
					</marker>
				</defs>
				${paths}
			</svg>`;
	}

	get_stage_html(stage, column) {
		const count = this.columns[column].length;
		const icon = stage.is_return ? RETURN_ICON : STAGE_ICONS[stage.doctype];
		const label = frappe.utils.escape_html(stage.label);
		return `
			<a class="relationship-map-stage" href="${frappe.utils.get_form_link(stage.doctype, "").replace(/\/$/, "")}"
				data-column="${column}" title="${__("Open in List View")}"
				style="left: ${this.get_left(column)}px; width: ${CARD_WIDTH}px;">
				<span class="relationship-map-stage-icon">${frappe.utils.icon(icon, "md")}</span>
				<span class="relationship-map-stage-label">${label}${count > 1 ? ` (${count})` : ""}</span>
			</a>`;
	}

	get_card_html(doc, index) {
		const { left, top } = this.positions[index];
		const escape = frappe.utils.escape_html;
		const classes = ["relationship-map-card"];
		if (index === this.map.origin) classes.push("is-origin");
		if (doc.docstatus === 2) classes.push("is-cancelled");

		const party = doc.party ? escape(__(doc.party)) : "";
		const amount = doc.amount == null ? "" : format_currency(doc.amount, doc.currency);
		return `
			<a class="${classes.join(" ")}" data-index="${index}" draggable="false"
				href="${frappe.utils.get_form_link(doc.doctype, doc.name)}"
				${index === this.map.origin ? 'aria-current="true"' : ""}
				style="left: ${left}px; top: ${top}px; width: ${CARD_WIDTH}px; height: ${CARD_HEIGHT}px;">
				<span class="relationship-map-name" title="${escape(doc.name)}">${escape(doc.name)}</span>
				<span class="relationship-map-party" title="${party}">${party}</span>
				<span class="indicator-pill ${get_status_color(doc.status)}">${escape(__(doc.status))}</span>
				<span class="relationship-map-amount">${amount}</span>
				<span class="relationship-map-date">${
					doc.date ? frappe.datetime.str_to_user(doc.date, false, true) : ""
				}</span>
			</a>`;
	}

	// --- interaction ---

	setup_navigation() {
		this.$canvas.on("click", "a", (e) => {
			// leave opening in a new tab to the browser
			if (e.ctrlKey || e.metaKey || e.shiftKey) return;
			e.preventDefault();

			const { index, column } = e.currentTarget.dataset;
			this.dialog.hide();
			if (index !== undefined) {
				const doc = this.map.documents[index];
				frappe.set_route("Form", doc.doctype, doc.name);
			} else {
				const names = this.columns[column].map((i) => this.map.documents[i].name);
				frappe.set_route("List", this.map.stages[column].doctype, { name: ["in", names] });
			}
		});
	}

	setup_highlight() {
		this.$canvas.on("mouseenter focusin", ".relationship-map-card", (e) => {
			const { index } = e.currentTarget.dataset;
			this.$canvas
				.find(`path[data-source="${index}"], path[data-target="${index}"]`)
				.addClass("is-active");
		});
		this.$canvas.on("mouseleave focusout", ".relationship-map-card", () =>
			this.$canvas.find("path.is-active").removeClass("is-active")
		);
	}

	setup_pan_and_zoom() {
		const viewport = this.$viewport.get(0);
		let drag = null;
		let dragged = false;

		viewport.addEventListener("pointerdown", (e) => {
			dragged = false;
			if (e.button === 0) drag = { id: e.pointerId, x: e.clientX, y: e.clientY };
		});
		viewport.addEventListener("pointermove", (e) => {
			if (!drag || e.pointerId !== drag.id) return;
			const [dx, dy] = [e.clientX - drag.x, e.clientY - drag.y];
			if (!dragged) {
				if (Math.hypot(dx, dy) < DRAG_THRESHOLD) return;
				dragged = true;
				// capturing earlier would turn clicks on cards into clicks on the viewport
				viewport.setPointerCapture(e.pointerId);
			}
			drag.x = e.clientX;
			drag.y = e.clientY;
			this.move_to(this.x + dx, this.y + dy);
		});
		for (const event of ["pointerup", "pointercancel"]) {
			viewport.addEventListener(event, () => (drag = null));
		}
		viewport.addEventListener("dragstart", (e) => e.preventDefault());
		viewport.addEventListener(
			"click",
			(e) => {
				if (!dragged) return;
				e.preventDefault();
				e.stopPropagation();
			},
			true
		);

		viewport.addEventListener(
			"wheel",
			(e) => {
				e.preventDefault();
				// trackpad pinches are reported as ctrl + wheel
				if (e.ctrlKey || e.metaKey) {
					const { left, top } = viewport.getBoundingClientRect();
					this.zoom_by(Math.exp(-e.deltaY / 200), e.clientX - left, e.clientY - top);
				} else {
					this.move_to(this.x - e.deltaX, this.y - e.deltaY);
				}
			},
			{ passive: false }
		);

		// the browser scrolls a focused card into view, which would add to the pan offset
		viewport.addEventListener("focusin", (e) => {
			viewport.scrollTo(0, 0);
			const { index } = e.target.dataset;
			if (index !== undefined && e.target.matches(":focus-visible")) this.reveal(index);
		});
	}

	fit() {
		const { clientWidth, clientHeight } = this.$viewport.get(0);
		if (!this.map || !clientWidth) return;

		this.zoom = Math.max(this.get_fitting_zoom(), MIN_ZOOM);
		this.move_to(Math.max((clientWidth - this.width * this.zoom) / 2, 0), 0);
	}

	// The whole map if that is readable, otherwise the part around the document it was opened from.
	show_origin() {
		this.fit();
		if (!this.map || !this.zoom || this.zoom >= READABLE_ZOOM) return;

		this.zoom = READABLE_ZOOM;
		const { clientWidth } = this.$viewport.get(0);
		const { left } = this.positions[this.map.origin];
		const centered = clientWidth / 2 - (left + CARD_WIDTH / 2) * this.zoom;
		this.move_to(Math.min(Math.max(centered, clientWidth - this.width * this.zoom), 0), 0);
		this.reveal(this.map.origin);
	}

	get_fitting_zoom() {
		const { clientWidth, clientHeight } = this.$viewport.get(0);
		return Math.min(clientWidth / this.width, clientHeight / this.height, 1);
	}

	// Zooms around the given point of the viewport, or its center.
	zoom_by(factor, x, y) {
		if (!this.map) return;
		const { clientWidth, clientHeight } = this.$viewport.get(0);
		x ??= clientWidth / 2;
		y ??= clientHeight / 2;

		const zoom = Math.min(Math.max(this.zoom * factor, MIN_ZOOM), MAX_ZOOM);
		const ratio = zoom / this.zoom;
		this.zoom = zoom;
		this.move_to(x - (x - this.x) * ratio, y - (y - this.y) * ratio);
	}

	// Pans to center the card, in the directions it is not fully visible in.
	reveal(index) {
		const { clientWidth, clientHeight } = this.$viewport.get(0);
		const { left, top } = this.positions[index];
		const get_offset = (offset, start, size, available) => {
			const position = offset + start * this.zoom;
			const scaled_size = size * this.zoom;
			if (position >= 0 && position + scaled_size <= available) return offset;
			return (available - scaled_size) / 2 - start * this.zoom;
		};
		this.move_to(
			get_offset(this.x, left, CARD_WIDTH, clientWidth),
			get_offset(this.y, top, CARD_HEIGHT, clientHeight)
		);
	}

	move_to(x, y) {
		if (!this.map) return;
		// keep part of the map within reach
		const margin = 80;
		const { clientWidth, clientHeight } = this.$viewport.get(0);
		this.x = Math.min(Math.max(x, margin - this.width * this.zoom), clientWidth - margin);
		this.y = Math.min(Math.max(y, margin - this.height * this.zoom), clientHeight - margin);
		this.$canvas.css("transform", `translate(${this.x}px, ${this.y}px) scale(${this.zoom})`);
	}
};

function get_status_color(status) {
	const color = Object.keys(STATUS_COLORS).find((key) => STATUS_COLORS[key].includes(status));
	return color || "blue";
}

for (const doctype of Object.keys(STAGE_ICONS)) {
	frappe.ui.form.on(doctype, {
		refresh(frm) {
			if (frm.is_new()) return;
			frm.add_custom_button(
				__("Relationship Map"),
				() => new erpnext.utils.RelationshipMap({ doctype: frm.doctype, name: frm.docname }),
				__("View")
			);
		},
	});
}
