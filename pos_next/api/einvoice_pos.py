# Copyright (c) 2026, Tuanbd and contributors
"""Cashier issues the e-invoice from the POS right after the sale (PM-FEAT-00094 Ha Vang)."""

from __future__ import annotations

from typing import Any, Dict

import frappe
from frappe import _
from frappe.utils import cint

from pos_next.api.einvoice_self_service import (
	_company_uses_einvoice,
	_issue_via_provider,
	_meta_has_si_field,
	_resolve_buyer_master_by_tax_id,
)

# Ha Vang (Vu Quoc Hung, 26/11, ND 254/2026 Phu luc muc 4b): an individual buyer
# is always written as this name, nothing else; the core then drops the
# address/phone of the Customer record. Same text as the core constant.
try:
	from mbwnext_einvoice.integrations.common import ANONYMOUS_CONSUMER_NAME
except ImportError:
	ANONYMOUS_CONSUMER_NAME = "Bán cho người tiêu dùng"

BUYER_FIELDS = (
	"pos_einvoice_buyer_name",
	"pos_einvoice_buyer_tax_id",
	"pos_einvoice_buyer_address",
	"pos_einvoice_buyer_email",
	"pos_einvoice_buyer_phone",
)


def _load_invoice(sales_invoice: str):
	if not sales_invoice or not frappe.db.exists("Sales Invoice", sales_invoice):
		return None
	# Read permission carries the till's User Permission: a cashier only reaches bills of their own till
	if not frappe.has_permission("Sales Invoice", "read", sales_invoice):
		frappe.throw(_("You don't have permission to view this invoice"), frappe.PermissionError)
	return frappe.get_doc("Sales Invoice", sales_invoice)


def _can_issue_permission(si) -> bool:
	"""Issuing is a tax document: same right as the desk button, submit on this Sales Invoice."""
	return bool(frappe.has_permission("Sales Invoice", "submit", si.name))


def _blocked_reason(si) -> str:
	if si.docstatus != 1:
		return _("The invoice is not completed yet.")
	if si.is_return:
		return _("Return invoices are adjusted by the accountant, not from the POS.")
	if not _company_uses_einvoice(si.company):
		return _("E-invoicing is not enabled for this company.")
	return ""


def _customer_prefill(si) -> Dict[str, str]:
	"""Buyer data the cashier starts from: what is staged on the bill, else the customer master."""
	staged = {f: (si.get(f) or "").strip() for f in BUYER_FIELDS if _meta_has_si_field(f)}
	if staged.get("pos_einvoice_buyer_name"):
		return {
			"buyer_name": staged.get("pos_einvoice_buyer_name", ""),
			"tax_id": staged.get("pos_einvoice_buyer_tax_id", ""),
			"address": staged.get("pos_einvoice_buyer_address", ""),
			"email": staged.get("pos_einvoice_buyer_email", ""),
			"phone": staged.get("pos_einvoice_buyer_phone", ""),
		}

	tax_id = (si.get("tax_id") or frappe.db.get_value("Customer", si.customer, "tax_id") or "").strip()
	address, phone = "", ""
	try:
		from mbwnext_einvoice.integrations.common import buyer_address_and_mobile

		address, phone = buyer_address_and_mobile(si)
	except Exception:
		pass
	return {
		"buyer_name": si.customer_name or si.customer or "",
		"tax_id": tax_id,
		"address": address or "",
		"email": (si.get("contact_email") or "").strip(),
		"phone": phone or (si.get("contact_mobile") or "").strip(),
	}


def _has_preview(company: str) -> bool:
	"""Draft before issuing: only VNPT, and only with an mbwnext_einvoice that has the draft function."""
	if (frappe.db.get_value("Company", company, "provider") or "").strip() != "VNPT":
		return False
	try:
		from mbwnext_einvoice.integrations.common import normalize_buyer_input  # noqa: F401
		from mbwnext_einvoice.integrations.vnpt.service import preview_invoice_from_sales_invoice  # noqa: F401
	except ImportError:
		return False
	return True


@frappe.whitelist()
def get_pos_einvoice_state(sales_invoice: str) -> Dict[str, Any]:
	"""Can this bill get its e-invoice from the POS, and with which buyer data to start."""
	si = _load_invoice(sales_invoice)
	if not si:
		# Sold offline and not synced yet: the bill is not on the server
		return {"can_issue": False, "reason": _("The invoice is still syncing. Try again in a moment.")}
	if cint(si.get("created_einvoice")):
		return {
			"can_issue": False,
			"issued": True,
			"einvoice_no": si.get("einvoice_no") or "",
			"cqt_status": si.get("einvoice_cqt_status") or "",
		}
	reason = _blocked_reason(si)
	if not reason and not _can_issue_permission(si):
		reason = _("You don't have permission to issue the e-invoice for this invoice")
	if reason:
		return {"can_issue": False, "reason": reason}
	prefill = _customer_prefill(si)
	return {
		"can_issue": True,
		"prefill": prefill,
		# Individual is the default; the cashier switches to Company on purpose
		"buyer_type": "retail",
		"consumer_name": ANONYMOUS_CONSUMER_NAME,
		"has_preview": _has_preview(si.company),
	}


@frappe.whitelist()
def lookup_buyer(tax_id: str) -> Dict[str, Any]:
	"""Company name and address from the customer list by tax code (no call to the tax authority)."""
	return _resolve_buyer_master_by_tax_id(tax_id or "")


@frappe.whitelist()
def issue_pos_einvoice(
	sales_invoice: str,
	buyer_type: str = "retail",
	buyer_name: str | None = None,
	tax_id: str | None = None,
	address: str | None = None,
	email: str | None = None,
	phone: str | None = None,
	wants_invoice: int | str | None = 0,
) -> Dict[str, Any]:
	"""Stage the buyer on the bill, then issue through the company's provider (same path as the QR page)."""
	from mbwnext_einvoice.integrations.common import ensure_valid_buyer_tax_code

	si = _load_invoice(sales_invoice)
	if not si:
		frappe.throw(_("The invoice is still syncing. Try again in a moment."))
	if not _can_issue_permission(si):
		frappe.throw(
			_("You don't have permission to issue the e-invoice for this invoice"), frappe.PermissionError
		)
	if cint(si.get("created_einvoice")):
		frappe.throw(_("E-invoice {0} has already been issued for this invoice.").format(si.get("einvoice_no") or ""))
	reason = _blocked_reason(si)
	if reason:
		frappe.throw(reason)

	buyer_name = (buyer_name or "").strip()
	tax_id = "".join((tax_id or "").split())
	address = (address or "").strip()
	email = (email or "").strip()
	phone = (phone or "").strip()

	if buyer_type == "company":
		if not tax_id:
			frappe.throw(_("Please enter the company's tax code."))
		ensure_valid_buyer_tax_code(tax_id)
		if not buyer_name:
			buyer_name = (_resolve_buyer_master_by_tax_id(tax_id).get("name") or "").strip()
		if not buyer_name:
			frappe.throw(_("Please enter the company name."))
		if not address:
			frappe.throw(_("Please enter the company address."))
	elif cint(wants_invoice):
		# Individual who asks for an invoice: tax code = 12-digit citizen ID, full name, address (Ha Vang, 27/11)
		if not tax_id:
			frappe.throw(_("Please enter the customer's tax code / citizen ID."))
		ensure_valid_buyer_tax_code(tax_id)
		if not buyer_name:
			frappe.throw(_("Please enter the customer's full name."))
		if not address:
			frappe.throw(_("Please enter the customer's address."))
	else:
		# Individual who does not want an invoice: nothing the till sends is kept (Decree 254/2026)
		buyer_name, tax_id, address, email, phone = ANONYMOUS_CONSUMER_NAME, "", "", "", ""

	if email and not frappe.utils.validate_email_address(email):
		frappe.throw(_("Email {0} is not valid.").format(email))

	staged = dict(
		zip(BUYER_FIELDS, (buyer_name, tax_id, address, email, phone)),
	)
	staged = {k: v for k, v in staged.items() if _meta_has_si_field(k)}
	if staged:
		frappe.db.set_value("Sales Invoice", si.name, staged, update_modified=False)
		frappe.db.commit()

	result = _issue_via_provider(si.name)
	if _meta_has_si_field("pos_self_service_einvoice_status"):
		frappe.db.set_value("Sales Invoice", si.name, "pos_self_service_einvoice_status", "Issued", update_modified=False)
		frappe.db.commit()

	issued = frappe.db.get_value(
		"Sales Invoice", si.name, ["einvoice_no", "einvoice_cqt_status"], as_dict=True
	)
	return {
		"ok": True,
		"einvoice_no": issued.einvoice_no or result.get("einvoice_no") or "",
		"cqt_status": issued.einvoice_cqt_status or "",
		"paired_return": result.get("paired_return"),
	}


@frappe.whitelist()
def preview_pos_einvoice(
	sales_invoice: str,
	buyer_type: str = "retail",
	buyer_name: str | None = None,
	tax_id: str | None = None,
	address: str | None = None,
	email: str | None = None,
	phone: str | None = None,
	wants_invoice: int | str | None = 0,
) -> Dict[str, Any]:
	"""Draft of the e-invoice the cashier is about to issue: no call to the provider, nothing saved.

	Same checks as issue_pos_einvoice except the submit right: reading the bill is enough to see a draft.
	Only VNPT has a draft; for other providers, or a site whose
	mbwnext_einvoice has no draft function yet, returns {"available": False} and the dialog skips it.
	"""
	si = _load_invoice(sales_invoice)
	if not si:
		frappe.throw(_("The invoice is still syncing. Try again in a moment."))
	if cint(si.get("created_einvoice")):
		frappe.throw(_("E-invoice {0} has already been issued for this invoice.").format(si.get("einvoice_no") or ""))
	reason = _blocked_reason(si)
	if reason:
		frappe.throw(reason)

	if not _has_preview(si.company):
		return {"available": False}
	from mbwnext_einvoice.integrations.common import normalize_buyer_input
	from mbwnext_einvoice.integrations.vnpt.service import preview_invoice_from_sales_invoice

	if buyer_type == "company" and tax_id and not (buyer_name or "").strip():
		# Same as issue_pos_einvoice: a company left without a name takes it from the customer list
		buyer_name = _resolve_buyer_master_by_tax_id("".join(tax_id.split())).get("name") or ""
	staged = normalize_buyer_input(
		buyer_type=buyer_type,
		wants_invoice=wants_invoice,
		buyer_name=buyer_name,
		tax_id=tax_id,
		address=address,
		email=email,
		phone=phone,
	)
	old_ignore = frappe.flags.ignore_permissions
	frappe.flags.ignore_permissions = True
	try:
		draft = preview_invoice_from_sales_invoice(si.name, staged)
	finally:
		frappe.flags.ignore_permissions = old_ignore
	return {"available": True, **draft}
