<template>
	<!-- The sidebar's place on a phone: the pages used most are tabs, everything else is under More -->
	<div class="portal-mobile-nav portal-no-print">
		<MobileNav :aria-label="__('Main')">
			<MobileNavItem v-for="tab in tabs" :key="tab.route" v-bind="tab" :active="isActive(tab.route)" />
			<MobileNavItem
				:label="__('More')"
				:active="more.some((page) => isActive(page.route))"
				@click="open = true"
			>
				<template #default="{ active }">
					<span class="relative">
						<Icon
							icon="lucide-menu"
							class="size-6"
							:class="active ? 'text-ink-gray-8' : 'text-ink-gray-5'"
						/>
						<span
							v-if="unreadCount"
							class="absolute -end-0.5 -top-0.5 size-2 rounded-full bg-surface-red-5"
						/>
					</span>
				</template>
			</MobileNavItem>
		</MobileNav>

		<BottomSheet v-model:open="open">
			<div class="flex flex-col px-3 pb-6">
				<!-- `stop`: the panel closes on any click that reaches the document, this one included -->
				<button type="button" :class="ROW" @click.stop="choose(() => emit('notifications'))">
					<Icon icon="lucide-bell" class="size-5 text-ink-gray-6" />
					{{ __("Notifications") }}
					<Badge v-if="unreadCount" class="ms-auto" theme="red" :label="String(unreadCount)" />
				</button>
				<button
					v-for="page in more"
					:key="page.route"
					type="button"
					:class="ROW"
					:aria-current="isActive(page.route) ? 'page' : undefined"
					@click="choose(() => $router.push(page.route))"
				>
					<Icon :icon="page.icon" class="size-5 text-ink-gray-6" />
					{{ page.label }}
				</button>
				<div class="mt-2 border-t border-outline-gray-1 pt-2">
					<p class="truncate px-3 py-2 text-base text-ink-gray-5">{{ account }}</p>
					<button
						v-for="option in accountOptions"
						:key="option.label"
						type="button"
						:class="ROW"
						@click="choose(option.onClick)"
					>
						<Icon :icon="option.icon" class="size-5 text-ink-gray-6" />
						{{ option.label }}
					</button>
				</div>
			</div>
		</BottomSheet>
	</div>
</template>

<script setup lang="ts">
import { computed, getCurrentInstance, ref } from "vue";
import { Badge, BottomSheet, Icon, MobileNav, MobileNavItem } from "frappe-ui";
import { __ } from "@app/lib/translate";

defineOptions({ name: "PortalMobileNav" });

type MenuOption = { label: string; icon: string; onClick: () => void };

const props = defineProps<{
	unreadCount?: number;
	/** Who is signed in, above the account options. */
	account?: string;
	/** The sidebar's account menu, so the two never differ. */
	menu?: { options: MenuOption[] }[];
}>();
const emit = defineEmits<{ notifications: [] }>();

const ROW =
	"flex h-11 w-full items-center gap-3 rounded-4 px-3 text-start text-lg text-ink-gray-8 active:bg-surface-gray-2";

const open = ref(false);

// short names: five tabs share the width of a phone
const tabs = computed(() => [
	{ label: __("Home"), icon: "lucide-house", route: "/" },
	{ label: __("RFQs"), icon: "lucide-inbox", route: "/rfqs" },
	{ label: __("Orders"), icon: "lucide-shopping-cart", route: "/purchase-orders" },
	{ label: __("Invoices"), icon: "lucide-receipt-text", route: "/invoices" },
]);
const more = computed(() => [
	{ label: __("Quotations"), icon: "lucide-file-text", route: "/quotations" },
	{ label: __("Receipts"), icon: "lucide-package-check", route: "/receipts" },
]);
const accountOptions = computed(() => (props.menu ?? []).flatMap((group) => group.options));

const globals = getCurrentInstance()?.appContext.config.globalProperties;

/** A document's page keeps its list's tab lit. */
function isActive(route: string) {
	const path = globals?.$route?.path ?? "";
	return path === route || (route !== "/" && path.startsWith(`${route}/`));
}

function choose(action: () => void) {
	open.value = false;
	action();
}
</script>

<style>
/* The height of frappe-ui's MobileNav: its 56px tabs and the line above them. */
:root {
	--portal-mobile-nav-height: calc(57px + env(safe-area-inset-bottom, 0px));
}
.portal-mobile-nav {
	display: none;
}
@media screen and (max-width: 767px) {
	.portal-mobile-nav {
		position: fixed;
		inset: auto 0 0;
		z-index: 10;
		display: block;
		padding-bottom: env(safe-area-inset-bottom, 0px);
		background: var(--surface-elevation-2);
	}
	.portal-sidebar-wrap > [data-slot="sidebar"],
	.portal-sidebar-edge,
	.portal-sidebar-arrow {
		display: none !important;
	}
	.portal-print-page {
		padding-bottom: var(--portal-mobile-nav-height);
	}
	/* the notification panel hangs off the sidebar, so here it fills the page above the tabs */
	#portal-notifications {
		position: fixed !important;
		inset: 0 0 var(--portal-mobile-nav-height) !important;
		width: auto !important;
		min-height: 0 !important;
		border: 0 !important;
		box-shadow: none !important;
	}
	/* a message shows above the tabs, and no wider than the screen */
	[data-sonner-toaster][data-y-position="bottom"] {
		bottom: calc(var(--portal-mobile-nav-height) + 12px) !important;
	}
	[data-sonner-toast] {
		max-width: 100%;
	}
}
</style>
