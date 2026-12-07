(() => {
	"use strict";

	// BUG-001: Ensure Escape closes open Frappe filter popovers even if focus stayed on trigger/body
	document.addEventListener(
		"keydown",
		(event) => {
			if (event.key !== "Escape") {
				return;
			}
			const openPanels = Array.from(
				document.querySelectorAll('.es-popover.filter-popover[data-state="open"], .es-popover[data-state="open"]')
			);
			if (!openPanels.length) {
				return;
			}
			// Don't steal Escape if a nested popup inside the panel is open
			if (document.querySelector(".datepicker.active, .awesomplete > ul:not([hidden])")) {
				return;
			}
			const panel = openPanels[openPanels.length - 1];
			const trigger = panel.id
				? document.querySelector(`[aria-controls="${panel.id}"]`)
				: document.querySelector('.filter-button[aria-expanded="true"]');

			if (!panel.contains(document.activeElement)) {
				event.preventDefault();
				event.stopPropagation();
				panel.dispatchEvent(
					new KeyboardEvent("keydown", {
						key: "Escape",
						code: "Escape",
						bubbles: true,
						cancelable: true,
					})
				);
				if (document.body.contains(panel) && trigger) {
					trigger.click();
				}
				if (trigger && typeof trigger.focus === "function") {
					setTimeout(() => trigger.focus({ preventScroll: true }), 0);
				}
			}
		},
		true
	);

	// BUG-003: Replace data-fieldtype="undefined" rendered by Frappe group-by sidebar items
	function sanitizeListSidebarFieldtypes(root = document) {
		const broken = root.querySelectorAll('.list-sidebar [data-fieldtype="undefined"]');
		broken.forEach((el) => {
			const fieldname = el.getAttribute("data-fieldname");
			if (fieldname === "owner" || fieldname === "assigned_to") {
				el.setAttribute("data-fieldtype", "Link");
			} else {
				el.removeAttribute("data-fieldtype");
			}
		});
	}

	// BUG-001 & BUG-002: Ensure workspace shortcut cards can receive keyboard focus cleanly
	function enhanceWorkspaceShortcuts(root = document) {
		const cards = root.querySelectorAll(".widget.shortcut-widget-box");
		cards.forEach((card) => {
			const focusable = card.querySelector("a, button, [tabindex]");
			if (!focusable && !card.hasAttribute("tabindex")) {
				card.setAttribute("tabindex", "0");
			}
		});
	}

	function runDomEnhancements() {
		sanitizeListSidebarFieldtypes();
		enhanceWorkspaceShortcuts();
	}

	if (document.readyState === "loading") {
		document.addEventListener("DOMContentLoaded", runDomEnhancements);
	} else {
		runDomEnhancements();
	}

	if (window.frappe && frappe.router && typeof frappe.router.on === "function") {
		frappe.router.on("change", () => {
			setTimeout(runDomEnhancements, 150);
		});
	}

	if (typeof MutationObserver !== "undefined") {
		const observer = new MutationObserver((mutations) => {
			for (const m of mutations) {
				if (m.addedNodes && m.addedNodes.length) {
					sanitizeListSidebarFieldtypes(document);
					break;
				}
			}
		});
		const startObserver = () => {
			if (document.body) {
				observer.observe(document.body, { childList: true, subtree: true });
			}
		};
		if (document.body) {
			startObserver();
		} else {
			document.addEventListener("DOMContentLoaded", startObserver);
		}
	}
})();
