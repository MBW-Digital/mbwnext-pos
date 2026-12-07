<template>
	<Dialog v-model="show" :options="{ title: __('Issue E-Invoice'), size: draft ? '2xl' : 'lg' }">
		<template #body-content>
			<div class="flex flex-col gap-4 text-start">
				<div v-if="loading" class="flex items-center justify-center py-8">
					<div class="animate-spin rounded-full h-8 w-8 border-b-2 border-blue-500"></div>
				</div>

				<!-- Đã xuất (vừa xuất xong, hoặc xuất từ trước) -->
				<div v-else-if="issued" class="text-center py-4">
					<div class="mx-auto flex items-center justify-center h-12 w-12 rounded-full bg-green-100">
						<svg class="h-6 w-6 text-green-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
							<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />
						</svg>
					</div>
					<h3 class="mt-3 text-base font-semibold text-gray-900">
						{{ issued.einvoice_no ? __('E-invoice issued, No. {0}', [issued.einvoice_no]) : __('E-invoice issued') }}
					</h3>
					<p v-if="cqtLabel" class="mt-1 text-sm text-gray-600">{{ cqtLabel }}</p>
					<p v-if="issued.paired_return?.ok === false" class="mt-3 text-sm text-red-700">
						{{ __('The decrease adjustment for return {0} failed: {1}. The accountant must issue it from the return.', [issued.paired_return.sales_invoice, issued.paired_return.error]) }}
					</p>
				</div>

				<!-- Không xuất được từ POS -->
				<div v-else-if="blockedReason" class="py-4 text-sm text-gray-700">{{ blockedReason }}</div>

				<template v-else>
					<p class="text-sm text-gray-600">{{ __('Invoice {0}', [invoiceName]) }}</p>

					<!-- Bản nháp: đúng dữ liệu sẽ gửi VNPT, chưa gửi gì (PM-FEAT-00094, chị Hằng duyệt 07/12) -->
					<div v-if="draft" class="flex flex-col gap-3">
						<p class="text-sm font-semibold text-gray-900">{{ __('E-invoice draft: check before issuing') }}</p>
						<p v-for="(m, i) in draft.problems || []" :key="'p' + i" class="text-sm text-red-700 bg-red-50 border border-red-200 rounded-lg p-2">{{ m }}</p>
						<div class="grid grid-cols-1 sm:grid-cols-2 gap-3 text-sm">
							<div class="rounded-lg border border-gray-200 p-3">
								<p class="text-xs font-semibold uppercase tracking-wide text-gray-500">{{ __('Seller details') }}</p>
								<p class="font-medium text-gray-900">{{ draft.seller?.Ten }}</p>
								<p v-if="draft.seller?.MST" class="text-gray-700">{{ __('Tax code') }}: {{ draft.seller.MST }}</p>
								<p v-if="draft.seller?.DChi" class="text-gray-700">{{ draft.seller.DChi }}</p>
							</div>
							<div class="rounded-lg border border-blue-200 bg-blue-50 p-3">
								<p class="text-xs font-semibold uppercase tracking-wide text-gray-500">{{ __('Buyer details') }}</p>
								<p class="font-medium text-gray-900">{{ draft.buyer?.name || draft.buyer?.unit_name }}</p>
								<p v-if="draft.buyer?.unit_name && draft.buyer.unit_name !== draft.buyer.name" class="text-gray-700">{{ __('Unit name') }}: {{ draft.buyer.unit_name }}</p>
								<p v-if="draft.buyer?.tax_id" class="text-gray-700">{{ __('Tax code') }}: {{ draft.buyer.tax_id }}</p>
								<p v-if="showAddress(draft.buyer?.address)" class="text-gray-700">{{ draft.buyer.address }}</p>
								<p v-if="draft.buyer?.phone" class="text-gray-700">{{ __('Phone') }}: {{ draft.buyer.phone }}</p>
								<p v-if="draft.buyer?.email" class="text-gray-700">{{ __('Email') }}: {{ draft.buyer.email }}</p>
							</div>
						</div>
						<p class="text-xs text-gray-500">
							{{ __('Form code') }} {{ draft.pattern }} · {{ __('Invoice series') }} {{ draft.serial }} · {{ __('Payment method') }} {{ draft.payment_method }}
						</p>
						<div class="overflow-x-auto rounded-lg border border-gray-200">
							<table class="min-w-full text-xs">
								<thead class="bg-gray-50 text-gray-600">
									<tr>
										<th class="px-2 py-1 text-start">#</th>
										<th class="px-2 py-1 text-start">{{ __('Item') }}</th>
										<th class="px-2 py-1 text-end">{{ __('Qty') }}</th>
										<th class="px-2 py-1 text-end">{{ __('Rate') }}</th>
										<th class="px-2 py-1 text-end">{{ __('Amount') }}</th>
										<th class="px-2 py-1 text-end">{{ __('Tax %') }}</th>
										<th class="px-2 py-1 text-end">{{ __('Tax') }}</th>
									</tr>
								</thead>
								<tbody>
									<tr v-for="it in draft.items || []" :key="it.stt" class="border-t border-gray-100">
										<td class="px-2 py-1">{{ it.stt }}</td>
										<td class="px-2 py-1">{{ it.name }}<span v-if="it.uom" class="text-gray-500"> ({{ it.uom }})</span></td>
										<td class="px-2 py-1 text-end">{{ num(it.qty) }}</td>
										<td class="px-2 py-1 text-end">{{ num(it.rate) }}</td>
										<td class="px-2 py-1 text-end">{{ num(it.amount) }}</td>
										<td class="px-2 py-1 text-end">{{ it.tax_rate }}</td>
										<td class="px-2 py-1 text-end">{{ num(it.tax) }}</td>
									</tr>
								</tbody>
							</table>
						</div>
						<div class="text-end text-sm">
							<p>{{ __('Total before tax') }}: <b>{{ money(draft.totals?.before_tax) }}</b> · {{ __('Tax') }}: <b>{{ money(draft.totals?.tax) }}</b></p>
							<p>{{ __('Grand total') }}: <b class="text-base">{{ money(draft.totals?.grand_total) }}</b></p>
							<p v-if="draft.totals?.in_words" class="text-xs text-gray-500">{{ draft.totals.in_words }}</p>
						</div>
					</div>

					<template v-if="!draft">
					<div class="grid grid-cols-2 gap-2">
						<button
							v-for="opt in buyerTypes"
							:key="opt.value"
							type="button"
							:class="[
								'py-2 px-3 rounded-lg border text-sm font-medium',
								form.buyer_type === opt.value
									? 'border-blue-500 bg-blue-50 text-blue-800'
									: 'border-gray-300 bg-white text-gray-700 hover:bg-gray-50',
							]"
							@click="selectBuyerType(opt.value)"
						>
							{{ opt.label }}
						</button>
					</div>

					<!-- Cá nhân: không lấy hoá đơn = "Bán cho người tiêu dùng" (NĐ 254/2026);
					     tick "Có lấy hoá đơn" thì điền MST = CCCD 12 số, họ tên, địa chỉ (Thắng chốt 27/11) -->
					<template v-if="form.buyer_type === 'retail'">
						<label class="flex items-center gap-2 rounded-lg border border-gray-300 px-3 py-2 cursor-pointer select-none">
							<input v-model="wantsInvoice" type="checkbox" class="h-4 w-4 rounded border-gray-300" @change="onWantsInvoiceChange" />
							<span class="text-sm font-medium text-gray-900">{{ __('Wants an invoice') }}</span>
						</label>
						<template v-if="!wantsInvoice">
							<div class="rounded-lg border border-gray-200 bg-gray-50 px-3 py-2">
								<p class="text-xs text-gray-500">{{ __('Customer') }}</p>
								<p class="text-sm font-semibold text-gray-900">{{ consumerName }}</p>
							</div>
						</template>
					</template>

					<template v-if="showBuyerFields">
						<div class="flex flex-col gap-1">
							<label for="einv-tax-id" class="text-xs font-medium text-gray-700">{{ isCompany ? __('Tax code') : __('Tax code / Citizen ID') }} *</label>
							<div class="flex gap-2">
								<input id="einv-tax-id" v-model="form.tax_id" class="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500 flex-1" inputmode="numeric" @blur="lookup" />
								<Button size="sm" variant="subtle" :loading="looking" @click="lookup">{{ __('Look up') }}</Button>
							</div>
							<p v-if="!isCompany" class="text-xs text-gray-500">{{ __('Individual: the tax code is the 12-digit citizen ID.') }}</p>
							<p v-if="lookupNote" class="text-xs text-gray-500">{{ lookupNote }}</p>
						</div>

						<div class="flex flex-col gap-1">
							<label for="einv-name" class="text-xs font-medium text-gray-700">{{ isCompany ? __('Company name') : __('Full name') }} *</label>
							<input id="einv-name" v-model="form.buyer_name" class="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500" />
						</div>

						<div class="flex flex-col gap-1">
							<label for="einv-address" class="text-xs font-medium text-gray-700">
								{{ __('Address') }} *
							</label>
							<input id="einv-address" v-model="form.address" class="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500" />
						</div>

						<div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
							<div class="flex flex-col gap-1">
								<label for="einv-email" class="text-xs font-medium text-gray-700">{{ __('Email to receive the invoice') }}</label>
								<input id="einv-email" v-model="form.email" type="email" class="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500" />
							</div>
							<div class="flex flex-col gap-1">
								<label for="einv-phone" class="text-xs font-medium text-gray-700">{{ __('Phone') }}</label>
								<input id="einv-phone" v-model="form.phone" class="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500" inputmode="tel" />
							</div>
						</div>
					</template>
					</template>

					<template v-if="needsConfirm">
						<div v-if="confirmStep === 1" class="rounded-lg border-2 border-red-300 bg-red-50 p-3">
							<p class="text-sm font-bold text-red-700">{{ __('Salesperson: ask the customer carefully whether they want an invoice.') }}</p>
							<p class="mt-1 text-xs text-red-700">{{ __('Only continue if the customer does not want an invoice.') }}</p>
						</div>
						<div v-else-if="confirmStep === 2" class="rounded-lg border-2 border-red-300 bg-red-50 p-3">
							<p class="text-sm font-bold text-red-700">
								{{ __('Issue the e-invoice for invoice {0} to customer "{1}"?', [invoiceName, consumerName]) }}
							</p>
							<p class="mt-1 text-xs text-red-700">{{ __('An issued e-invoice cannot be edited from the POS.') }}</p>
						</div>
					</template>

					<p v-if="error" class="text-sm text-red-700 bg-red-50 border border-red-200 rounded-lg p-3">{{ error }}</p>
				</template>
			</div>
		</template>
		<template #actions>
			<div class="flex gap-2 justify-end">
				<Button v-if="(confirmStep > 0 || draft) && !issued" variant="subtle" @click="backToForm">{{ __('Back') }}</Button>
				<Button v-else variant="subtle" @click="show = false">{{ __('Close') }}</Button>
				<Button
					v-if="canIssue && !issued"
					variant="solid"
					:theme="confirmStep > 0 ? 'red' : 'blue'"
					:loading="issuing || previewing"
					:disabled="stepLocked"
					@click="onIssueClick"
				>
					{{ issueLabel }}
				</Button>
			</div>
		</template>
	</Dialog>
</template>

<script setup>
import { Button, Dialog, call } from "frappe-ui"
import { computed, reactive, ref, watch } from "vue"
import { logger } from "@/utils/logger"
import { formatCurrency } from "@/utils/currency"

const log = logger.create("EInvoiceIssueDialog")

const props = defineProps({
	modelValue: Boolean,
	invoiceName: String,
})

const emit = defineEmits(["update:modelValue", "issued"])

const show = computed({
	get: () => props.modelValue,
	set: (val) => emit("update:modelValue", val),
})

const buyerTypes = [
	{ value: "retail", label: __("Individual") },
	{ value: "company", label: __("Business") },
]

const loading = ref(false)
const canIssue = ref(false)
const blockedReason = ref("")
const issued = ref(null)
const issuing = ref(false)
const looking = ref(false)
const lookupNote = ref("")
const error = ref("")
const form = reactive({ buyer_type: "retail", buyer_name: "", tax_id: "", address: "", email: "", phone: "" })
let prefill = {}
// Individual buyer: fixed name, two confirmations before issuing (Ha Vang, 26/11)
const consumerName = ref("Bán cho người tiêu dùng")
const confirmStep = ref(0)
// Individual who asks for an invoice gives tax code (= citizen ID), name and address
const wantsInvoice = ref(false)
const isCompany = computed(() => form.buyer_type === "company")
const showBuyerFields = computed(() => isCompany.value || wantsInvoice.value)
// Two confirmations only for "Bán cho người tiêu dùng"
const needsConfirm = computed(() => form.buyer_type === "retail" && !wantsInvoice.value)
// Same button for every step: lock it a moment after each step so a double tap
// cannot skip a confirmation the cashier never read
const stepLocked = ref(false)
let stepLockTimer = null
// Draft before issuing (VNPT only): null = not shown; previewOff = provider has no draft, skip the step
const draft = ref(null)
const previewing = ref(false)
const previewOff = ref(false)

const money = (x) => (x === "" || x == null ? "" : formatCurrency(Number(x), draft.value?.currency || "VND"))
// The core sends "." as the address of "Bán cho người tiêu dùng" (VNPT needs a value): nothing to show
const showAddress = (a) => !!a && a.trim() !== "."
const num = (x) => (x === "" || x == null ? "" : Number(x).toLocaleString("vi-VN"))

function lockStep() {
	stepLocked.value = true
	clearTimeout(stepLockTimer)
	stepLockTimer = setTimeout(() => {
		stepLocked.value = false
	}, 1000)
}

function backToForm() {
	confirmStep.value = 0
	draft.value = null
}

function buyerArgs() {
	// No invoice wanted: send nothing but the type, the server writes "Bán cho người tiêu dùng"
	return needsConfirm.value ? { buyer_type: "retail" } : { ...form, wants_invoice: wantsInvoice.value ? 1 : 0 }
}

const issueLabel = computed(() => {
	if (confirmStep.value === 1) return __("Customer does not want an invoice")
	if (confirmStep.value === 2) return __("Issue E-Invoice")
	if (!draft.value && !previewOff.value) return __("Preview E-Invoice")
	if (draft.value && needsConfirm.value) return __("Continue")
	return needsConfirm.value ? __("Issue") : __("Issue E-Invoice")
})

function clearBuyer() {
	Object.assign(form, { buyer_name: "", tax_id: "", address: "", email: "", phone: "" })
	lookupNote.value = ""
	error.value = ""
}

function selectBuyerType(type) {
	form.buyer_type = type
	confirmStep.value = 0
	wantsInvoice.value = false
}

// Ticking starts from empty fields: the walk-in customer's name/phone must not land on the invoice
function onWantsInvoiceChange() {
	confirmStep.value = 0
	clearBuyer()
}

async function onIssueClick() {
	if (stepLocked.value || previewing.value) return
	if (!draft.value && !previewOff.value) {
		// Always stop here: the draft, an error, or (provider has none) the button turns into "Issue"
		await preview()
		lockStep()
		return
	}
	if (needsConfirm.value && confirmStep.value < 2) {
		confirmStep.value += 1
		lockStep()
		return
	}
	issue()
}

async function preview() {
	previewing.value = true
	error.value = ""
	try {
		const r = await call("pos_next.api.einvoice_pos.preview_pos_einvoice", {
			sales_invoice: props.invoiceName,
			...buyerArgs(),
		})
		if (r?.available) draft.value = r
		else previewOff.value = true
	} catch (e) {
		log.error("Error building e-invoice draft:", e)
		error.value = errorText(e)
	} finally {
		previewing.value = false
	}
}

const cqtLabel = computed(() => {
	const map = {
		Accepted: __("accepted by tax authority"),
		Rejected: __("rejected by tax authority"),
		Sent: __("sent to tax authority"),
	}
	return map[issued.value?.cqt_status] || ""
})

function errorText(e) {
	const raw = e?.messages?.[0] || e?.message || String(e || "")
	// frappe-ui puts "ValidationError: ..." in front of the server message
	return raw.replace(/<[^>]+>/g, "").replace(/^[\w.]*(Error|Exception):\s*/, "").trim() || __("An unexpected error occurred.")
}

async function load() {
	loading.value = true
	canIssue.value = false
	blockedReason.value = ""
	issued.value = null
	error.value = ""
	lookupNote.value = ""
	confirmStep.value = 0
	wantsInvoice.value = false
	draft.value = null
	previewOff.value = false
	try {
		const state = await call("pos_next.api.einvoice_pos.get_pos_einvoice_state", {
			sales_invoice: props.invoiceName,
		})
		if (state.issued) {
			issued.value = state
		} else if (!state.can_issue) {
			blockedReason.value = state.reason || ""
		} else {
			canIssue.value = true
			prefill = state.prefill || {}
			consumerName.value = state.consumer_name || consumerName.value
			previewOff.value = !state.has_preview
			Object.assign(form, { buyer_type: state.buyer_type || "retail" }, prefill)
		}
	} catch (e) {
		log.error("Error loading e-invoice state:", e)
		blockedReason.value = errorText(e)
	} finally {
		loading.value = false
	}
}

async function lookup() {
	const digits = (form.tax_id || "").replace(/\D/g, "")
	if (digits.length < 10 || looking.value) return
	looking.value = true
	lookupNote.value = ""
	const company = isCompany.value
	try {
		const r = await call("pos_next.api.einvoice_pos.lookup_buyer", { tax_id: form.tax_id })
		// Tab, tick or tax code changed while waiting: the answer is for another buyer
		if (isCompany.value !== company || (form.tax_id || "").replace(/\D/g, "") !== digits) return
		if (r?.found) {
			if (company) {
				form.buyer_name = r.name || form.buyer_name
				form.address = r.address || form.address
			} else {
				// Individual: never overwrite what the cashier already typed
				form.buyer_name = form.buyer_name || r.name || ""
				form.address = form.address || r.address || ""
			}
			lookupNote.value = __("Filled from the customer list.")
		} else {
			lookupNote.value = company
				? __("Not in the customer list: enter the name and address as on the business registration.")
				: __("Not in the customer list: enter the full name and address as on the citizen ID.")
		}
	} catch (e) {
		log.error("Error looking up tax code:", e)
	} finally {
		looking.value = false
	}
}

async function issue() {
	if (issuing.value) return
	issuing.value = true
	error.value = ""
	try {
		const r = await call("pos_next.api.einvoice_pos.issue_pos_einvoice", {
			sales_invoice: props.invoiceName,
			...buyerArgs(),
		})
		issued.value = r
		emit("issued", r)
	} catch (e) {
		log.error("Error issuing e-invoice:", e)
		error.value = errorText(e)
		confirmStep.value = 0
		draft.value = null
	} finally {
		issuing.value = false
	}
}

// Sang tab Doanh nghiệp: khách chưa có MST thì để trống hết, không mang tên/SĐT khách lẻ sang hoá đơn công ty
watch(
	() => form.buyer_type,
	(type) => {
		if (loading.value) return
		error.value = ""
		lookupNote.value = ""
		if (type === "company") {
			Object.assign(
				form,
				prefill.tax_id ? { ...prefill } : { buyer_name: "", tax_id: "", address: "", email: "", phone: "" },
			)
		}
	},
)

watch(
	() => [form.buyer_type, form.buyer_name, form.tax_id, form.address, form.email, form.phone, wantsInvoice.value],
	() => {
		if (draft.value) backToForm()
	},
)

watch(
	() => props.modelValue,
	(open) => {
		if (open && props.invoiceName) load()
	},
	{ immediate: true },
)
</script>

