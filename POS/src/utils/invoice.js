/**
 * Invoice utility functions
 * Common helpers for invoice-related operations across the application
 */

/**
 * Get the appropriate CSS classes for invoice status badge
 * @param {Object} invoice - Invoice object with status and docstatus fields
 * @returns {string} Tailwind CSS classes for the status badge
 */
export function getInvoiceStatusColor(invoice) {
	const status = invoice.status?.toLowerCase()

	// Red for overdue, cancelled
	if (status === 'overdue' || invoice.docstatus === 2) {
		return 'bg-red-100 text-red-800'
	}

	// Orange for partly paid (partial payment received)
	if (status === 'partly paid' || status === 'partially paid') {
		return 'bg-orange-100 text-orange-800'
	}

	// Yellow for unpaid
	if (status === 'unpaid') {
		return 'bg-yellow-100 text-yellow-800'
	}

	// Blue for credit note issued
	if (status === 'credit note issued') {
		return 'bg-blue-100 text-blue-800'
	}

	// Green for paid, submitted
	if (status === 'paid' || invoice.docstatus === 1) {
		return 'bg-green-100 text-green-800'
	}

	// Gray for draft and others
	return 'bg-gray-100 text-gray-800'
}

/**
 * Get status color theme name for use with Badge component
 * @param {string} status - Invoice status string
 * @returns {string} Theme name (red, yellow, blue, green, gray)
 */
export function getInvoiceStatusTheme(status) {
	const statusLower = status?.toLowerCase()

	if (statusLower === 'overdue' || statusLower === 'cancelled') {
		return 'red'
	}

	if (statusLower === 'partly paid' || statusLower === 'partially paid') {
		return 'orange'
	}

	if (statusLower === 'unpaid') {
		return 'yellow'
	}

	if (statusLower === 'credit note issued') {
		return 'blue'
	}

	if (statusLower === 'paid') {
		return 'green'
	}

	return 'gray'
}

/**
 * Trạng thái HĐĐT của một hoá đơn (PM-TASK-00570), dùng chung cho Chi tiết hoá đơn và danh sách.
 * Chỉ có khi site có app hoá đơn điện tử (ô created_einvoice có trong dữ liệu) và hoá đơn đã gửi.
 * @returns {{label: string, short: string, style: object, canIssue?: boolean}|null}
 * label = nhãn đầy đủ (Chi tiết, tooltip); short = nhãn gọn cho thẻ danh sách
 */
export function getEinvoiceBadge(inv) {
	if (!inv || inv.docstatus !== 1 || !("created_einvoice" in inv)) return null
	// Màu đặt trực tiếp (Thắng 16/12): chưa xuất = chữ đỏ, đã xuất = chữ xanh.
	// Không dùng lớp Tailwind vì theme POS ép các màu về cùng tông hồng.
	const RED = { color: "#dc2626", backgroundColor: "#fee2e2" }
	const GREEN = { color: "#15803d", backgroundColor: "#dcfce7" }
	if (!inv.created_einvoice) {
		return { label: __("Not issued yet"), short: __("Not issued yet"), style: RED, canIssue: !inv.is_return }
	}
	const cqt = {
		Accepted: __("accepted by tax authority"),
		Rejected: __("rejected by tax authority"),
		Sent: __("sent to tax authority"),
	}[inv.einvoice_cqt_status]
	const label = inv.einvoice_no ? __("Issued, No. {0}", [inv.einvoice_no]) : __("Issued")
	return {
		label: cqt ? `${label} · ${cqt}` : label,
		// Thẻ cảm ứng không có rê chuột: CQT từ chối phải đọc được ngay trên nhãn gọn
		short: inv.einvoice_cqt_status === "Rejected" ? `${__("Issued")} · ${__("rejected by tax authority")}` : __("Issued"),
		// CQT từ chối thì hoá đơn chưa hợp lệ: chữ đỏ
		style: inv.einvoice_cqt_status === "Rejected" ? RED : GREEN,
	}
}
