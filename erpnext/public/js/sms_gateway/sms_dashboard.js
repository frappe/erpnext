// SMS Dashboard polish: sparkline, comparisons, chart headlines, low-credit state, rounding.
(() => {
	const HERO = "Credit Remaining";
	const BLUE = "#006eff";
	const RED = "#e24c4c";
	let cache = null;
	let loading = false;
	let fetched_at = 0;

	const card = (name) => document.querySelector(`.widget[data-widget-name="${CSS.escape(name)}"]`);

	function fetch_insights() {
		if (loading || Date.now() - fetched_at < 30000) return;
		loading = true;
		frappe
			.xcall("erpnext.sms_gateway.dashboard.insights")
			.then((r) => {
				cache = r;
				fetched_at = Date.now();
			})
			.finally(() => {
				loading = false;
				apply();
			});
	}

	function set_once(parent, cls, html) {
		let el = parent.querySelector(`:scope > .${cls}`);
		if (!el) {
			el = document.createElement("div");
			el.className = cls;
			parent.appendChild(el);
		}
		if (el.innerHTML !== html) el.innerHTML = html;
	}

	function sparkline(points) {
		const w = 300, h = 56, pad = 3;
		const max = Math.max(1, ...points.map((p) => p.n));
		const step = (w - pad * 2) / Math.max(1, points.length - 1);
		const xy = points.map((p, i) => [pad + i * step, h - pad - (p.n / max) * (h - pad * 2)]);
		const line = xy.map((c, i) => `${i ? "L" : "M"}${c[0].toFixed(1)},${c[1].toFixed(1)}`).join(" ");
		const area = `${line} L${xy[xy.length - 1][0].toFixed(1)},${h} L${xy[0][0].toFixed(1)},${h} Z`;
		const last = xy[xy.length - 1];
		return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img"
				aria-label="${__("Messages used per day, last 14 days")}">
			<path d="${area}" fill="${BLUE}" fill-opacity="0.12"></path>
			<path d="${line}" fill="none" stroke="${BLUE}" stroke-width="2" vector-effect="non-scaling-stroke"></path>
			<circle cx="${last[0]}" cy="${last[1]}" r="3.5" fill="${BLUE}"></circle></svg>
			<div class="sms-spark-caption">${__("Messages used, last 14 days")}</div>`;
	}

	function arrow(pct) {
		return pct > 0 ? "▲" : pct < 0 ? "▼" : "–";
	}

	function round_percent_text(root) {
		root.querySelectorAll(".percentage-stat-area, .card-stats").forEach((el) => {
			const t = el.textContent;
			const r = t.replace(/(\d+\.\d+)/g, (m) => String(Math.round(parseFloat(m))));
			if (r !== t && !el.children.length) el.textContent = r;
		});
	}

	const NUMBER_CARDS = ["Credit Remaining", "Low Credit Level", "Used Today", "Used This Month",
		"Used In Total", "Delivered Messages", "Failed Messages", "Waiting Messages"];

	function zero_fill() {
		NUMBER_CARDS.forEach((name) => {
			const num = card(name)?.querySelector(".number");
			if (!num) return;
			const t = num.textContent.trim();
			if (!t || /^(n\/a|null|undefined|nan|-)$/i.test(t)) num.textContent = "0";
		});
	}

	function apply() {
		zero_fill();
		if (!cache) return;
		const hero = card(HERO);
		if (hero) {
			hero.classList.toggle("sms-low", !!cache.low);
			const num = hero.querySelector(".number");
			if (num) num.style.color = cache.low ? RED : BLUE;
			set_once(hero, "sms-spark", sparkline(cache.spark));
			const level = format_number(cache.level, null, 0);
			set_once(
				hero,
				"sms-low-flag",
				cache.low
					? __("Low: under {0} credits. Top up soon.", [level])
					: __("Alert if it falls under {0} credits", [level])
			);
			hero.querySelector(":scope > .sms-low-flag").classList.toggle("is-low", !!cache.low);
		}

		Object.entries(cache.deltas).forEach(([name, d]) => {
			const el = card(name);
			if (!el) return;
			const html =
				d.pct === null
					? `<span class="sms-delta-arrow">▲</span> +${d.now} ${__("vs")} 0 ${__(d.vs)}`
					: `<span class="sms-delta-arrow">${arrow(d.pct)}</span> ${d.pct > 0 ? "+" : ""}${d.pct}% ${__("vs")} ${__(d.vs)}`;
			set_once(el, "sms-delta", html);
		});

		Object.entries(cache.charts).forEach(([name, c]) => {
			const el = card(name);
			if (!el) return;
			const title = el.querySelector(".widget-title .ellipsis");
			if (title && title.textContent !== c.headline) {
				title.textContent = c.headline;
				title.removeAttribute("title");
			}
			const sub = el.querySelector(".widget-subtitle");
			const text = c.last !== undefined ? `${c.sub} · ${__("today")} ${c.last}` : c.sub;
			if (sub && sub.textContent !== text) sub.textContent = text;
		});

		document.querySelectorAll(".widget.number-widget-box, .widget[data-widget-name]").forEach(round_percent_text);
	}

	let timer = null;
	function on_change() {
		if (timer) return;
		timer = setTimeout(() => {
			timer = null;
			if (!card(HERO)) return;
			fetch_insights();
			apply();
		}, 150);
	}

	$(document).ready(() => new MutationObserver(on_change).observe(document.body, { childList: true, subtree: true }));
})();
