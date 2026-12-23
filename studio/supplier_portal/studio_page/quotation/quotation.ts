/** Quotation detail: a quote the supplier sent, what became of it, and their conversation with the
 *  buyer about it. A revision is written on the RFQ page, where the form is. */

import { computed } from "vue"
import { usePortalIdentity } from "@app/composables/usePortalIdentity"
import { useSession } from "@app/composables/useSession"
import {
	billingAndDelivery,
	descriptionOf,
	EMPTY,
	formatDate,
	formatMoneyExact as formatMoney,
	formatQty,
	INK5,
	INK8,
	line,
	plainText,
	printDocument,
	RED,
	routeOpener,
	numbered,
} from "@app/utils"
import {
	quoteCanBeRevised,
	quoteIsUrgent,
	quoteNote,
	orderedOfQuoted,
	type OrderedElsewhere,
	statusText,
	rfqRoute,
	statusTheme,
	totalRows,
	supplierLine,
} from "@app/lib/documents"
import { usePortalNotifications } from "@app/composables/useNotifications"
import { usePortalDocument } from "@app/composables/usePortalDocument"
import { usePortalComments } from "@app/composables/usePortalComments"
import { __ } from "@app/lib/translate"

export default function setup(context) {
	// a revised quotation is cancelled; its old link opens the revision instead
	const { loaded, doc, notFound, failure, docId } = usePortalDocument(
		context, "quotation", __("We could not find this quotation"),
	)
	const { user } = useSession()
	const orderedElsewhere = computed<OrderedElsewhere>(() => doc.value.ordered_elsewhere || "")

	// ---------------------------------------------------------------- status
	const status = computed(() => statusText(doc.value.status))
	const theme = computed(() => statusTheme(doc.value.status))
	const note = computed(() => quoteNote(doc.value, orderedElsewhere.value))
	const responseNote = computed(() => note.value?.title ?? "")
	const responseTheme = computed(() => note.value?.theme ?? "gray")
	const responseIcon = computed(() => note.value?.icon ?? "")

	// the form for a revision is the RFQ's, filled in with this quote
	const canAct = computed(() => Boolean(doc.value.rfq) && quoteCanBeRevised(doc.value, orderedElsewhere.value))
	function revise() {
		context.router.push({ path: "/rfqs/" + encodeURIComponent(doc.value.rfq), query: { supplier: doc.value.supplier, revise: "1" } })
	}

	// ---------------------------------------------------------------- header
	const crumbs = computed(() => [
		{ label: __("Quotations"), route: "/quotations" },
		...(docId.value ? [{ label: docId.value }] : []),
	])

	const goTo = routeOpener(context)

	// ---------------------------------------------------------------- info
	const salesInfo = computed(() => {
		const till = doc.value.valid_till
		const rows: any[] = [
			...supplierLine(doc.value),
			line(__("Sent on"), formatDate(doc.value.transaction_date)),
			!till
				? line(__("Valid till"), EMPTY, INK5)
				: quoteIsUrgent(doc.value)
					? line(__("Valid till"), formatDate(till), RED, "500")
					: line(__("Valid till"), formatDate(till)),
		]
		if (doc.value.quotation_number) rows.push(line(__("Your ref."), doc.value.quotation_number))
		if (doc.value.rfq) {
			rows.push({ ...line(__("RFQ"), doc.value.rfq, INK8), route: rfqRoute(doc.value.rfq, doc.value.supplier) })
		}
		const orders: string[] = doc.value.orders ?? []
		orders.forEach((order, i) => {
			const label = i > 0 ? "" : orders.length > 1 ? __("Purchase orders") : __("Purchase order")
			rows.push({ ...line(label, order, INK8), key: "order:" + order, route: "/purchase-orders/" + encodeURIComponent(order) })
		})
		return rows
	})

	// the buyer's addresses: where to bill, and where to deliver; one row when they are one place
	const addressDetails = computed(() =>
		billingAndDelivery(doc.value, __("Bill and deliver to"), __("Bill to"), __("Deliver to")),
	)

	// ---------------------------------------------------------------- items
	const currency = computed(() => doc.value.currency || "")

	const itemsTitle = computed(() => __("Items quoted"))

	const items = computed(() =>
		(doc.value.items ?? []).map((row: any) => ({
			name: row.item_name || row.item_code,
			image: row.image,
			description: [
				row.expected_delivery_date ? __("delivery by {0}", [formatDate(row.expected_delivery_date)]) : "",
				descriptionOf(row),
			].filter(Boolean).join(" · "),
			ordered: orderedOfQuoted(row, doc.value.status, row.uom),
			qty: formatQty(row.qty, row.uom),
			rate: formatMoney(row.rate, currency.value),
			// the discount the rate comes from, under it
			rateCaption: row.discount_percentage
				? __("{0}% off", [row.discount_percentage])
				: "",
			amount: formatMoney(row.amount, currency.value),
		})),
	)

	// the server only sends photos when the print format shows them
	const itemImages = computed(() => items.value.some((item: any) => item.image))

	const totals = computed(() => totalRows(doc.value, currency.value))
	const amountInWords = computed(() => doc.value.in_words || "")
	const termsText = computed(() => plainText(doc.value.terms))

	// ---------------------------------------------------------------- comments
	const { comments, postComment, posting, clearing } = usePortalComments(
		context, "Supplier Quotation", "quotation", () => docId.value,
	)

	// ---------------------------------------------------------------- sidebar
	const { companyName, companyLogo } = usePortalIdentity(() => doc.value.company)
	// the buyer on this document: the portal's own brand can be another of their companies
	const buyerName = computed(() => doc.value.company || "")

	return {
		...usePortalNotifications(context),
		notFound, failure, loaded,
		crumbs, status, statusTheme: theme, goTo, canAct, revise, responseNote, responseTheme, responseIcon,
		// the document's own print format, as the customer portal prints; ERPNext lets a supplier's portal users print their own
		printDocument: () => printDocument("Supplier Quotation", docId.value),
		salesInfo, addressDetails,
		itemsTitle, items: numbered(items), itemImages, totals, amountInWords, termsText,
		comments, postComment, posting, clearing,
		companyName, companyLogo, buyerName, user,
	}
}
