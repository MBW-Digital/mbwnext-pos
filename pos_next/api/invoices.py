# -*- coding: utf-8 -*-
# Copyright (c) 2025, BrainWise and contributors
# For license information, please see license.txt

from __future__ import unicode_literals
import json
import frappe
from frappe import _
from frappe.utils import flt, cint, nowdate, nowtime, get_datetime, cstr, now_datetime, add_to_date
from erpnext.stock.doctype.batch.batch import get_batch_qty, get_batch_no
from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_bank_cash_account

try:
    from erpnext.accounts.doctype.pricing_rule.pricing_rule import (
        apply_pricing_rule as erpnext_apply_pricing_rule,
    )
    from erpnext.accounts.doctype.pricing_rule.utils import (
        get_applied_pricing_rules as erpnext_get_applied_pricing_rules,
    )
except Exception:  # pragma: no cover - ERPNext not installed in some environments
    erpnext_apply_pricing_rule = None
    erpnext_get_applied_pricing_rules = None

try:
    from erpnext.accounts.doctype.pricing_rule.utils import (
        apply_pricing_rule_on_transaction as erpnext_apply_pricing_rule_on_transaction,
        get_other_conditions as erpnext_get_other_conditions,
    )
except Exception:  # pragma: no cover
    erpnext_apply_pricing_rule_on_transaction = None
    erpnext_get_other_conditions = None


# ==========================================
# Helper Functions
# ==========================================


def standardize_pricing_rules(items):
    """
    Standardize pricing_rules field on invoice items.
    ERPNext expects a comma-separated string, but frontend/offline may send:
    - Python list: ["PRLE-0001", "PRLE-0002"]
    - JSON string: '["PRLE-0001"]' or '[\\n "PRLE-0001"\\n]'

    Args:
        items: List of item dicts to standardize (modified in place)
    """
    for item in items or []:
        pricing_rules = item.get("pricing_rules")
        if not pricing_rules:
            continue

        item["pricing_rules"] = _pricing_rule_to_string(pricing_rules)


def _pricing_rule_to_string(value):
    """
    Convert pricing_rules value to comma-separated string.
    Returns empty string if value is invalid/unparseable.
    """
    if not value:
        return ""

    # Already a list - join it
    if isinstance(value, list):
        return ",".join(str(r) for r in value if r)

    # Must be a string at this point
    if not isinstance(value, str):
        return ""

    stripped = value.strip()

    # Not JSON-like - return as-is (already a string like "PRLE-0001,PRLE-0002")
    if not stripped.startswith("["):
        return stripped

    # Try to parse JSON array
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, list):
            return ",".join(str(r) for r in parsed if r)
    except (json.JSONDecodeError, TypeError, ValueError):
        # Malformed JSON that looks like array - clear it to prevent issues
        frappe.log_error(
            f"Invalid pricing_rules JSON: {stripped[:100]}",
            "Pricing Rules Normalization"
        )
        return ""

    return ""


def _parse_pricing_rule_names(value):
    """Convert any pricing_rules value to a flat list of rule name strings."""
    if not value:
        return []
    if isinstance(value, list):
        return [str(r).strip() for r in value if r]
    if not isinstance(value, str):
        return []
    stripped = value.strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return [str(r).strip() for r in parsed if r]
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return [r.strip() for r in stripped.split(",") if r.strip()]


def get_payment_account(mode_of_payment, company):
    """
    Get account for mode of payment.
    Tries multiple fallback methods to find a suitable account.
    """
    # Try 1: Mode of Payment Account table
    account = frappe.db.get_value(
        "Mode of Payment Account",
        {"parent": mode_of_payment, "company": company},
        "default_account",
    )
    if account:
        return {"account": account}

    # Try 2: POS Payment Method from POS Profile
    account = frappe.db.sql(
        """
		SELECT ppm.default_account
		FROM `tabPOS Payment Method` ppm
		INNER JOIN `tabPOS Profile` pp ON ppm.parent = pp.name
		WHERE ppm.mode_of_payment = %s
		AND pp.company = %s
		AND ppm.default_account IS NOT NULL
		LIMIT 1
	""",
        (mode_of_payment, company),
        as_dict=1,
    )

    if account and account[0].default_account:
        return {"account": account[0].default_account}

    # Try 3: Company default cash account (for cash payments)
    if "cash" in mode_of_payment.lower():
        account = frappe.get_value("Company", company, "default_cash_account")
        if account:
            return {"account": account}

    # Try 4: Company default bank account
    account = frappe.get_value("Company", company, "default_bank_account")
    if account:
        return {"account": account}

    # Try 5: Any Cash/Bank account for the company
    account = frappe.db.get_value(
        "Account",
        {"company": company, "account_type": ["in", ["Cash", "Bank"]], "is_group": 0},
        "name",
    )
    if account:
        return {"account": account}

    # No account found - throw error
    frappe.throw(
        _(
            "Please set default Cash or Bank account in Mode of Payment {0} or set default accounts in Company {1}"
        ).format(mode_of_payment, company),
        title=_("Missing Account"),
    )


# ==========================================
# Stock Validation Functions
# ==========================================


def _get_available_stock(item):
    """Return available stock qty for an item row."""
    warehouse = item.get("warehouse")
    batch_no = item.get("batch_no")
    item_code = item.get("item_code")

    if not item_code or not warehouse:
        return 0

    if batch_no:
        return get_batch_qty(batch_no, warehouse) or 0

    # Get stock from Bin
    bin_qty = frappe.db.get_value(
        "Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"
    )
    return flt(bin_qty) or 0


def _collect_stock_errors(items):
    """Return list of items exceeding available stock."""
    errors = []
    for d in items:
        if flt(d.get("qty")) < 0:
            continue

        available = _get_available_stock(d)
        requested = flt(
            d.get("stock_qty")
            or (flt(d.get("qty")) * flt(d.get("conversion_factor") or 1))
        )

        if requested > available:
            errors.append(
                {
                    "item_code": d.get("item_code"),
                    "warehouse": d.get("warehouse"),
                    "requested_qty": requested,
                    "available_qty": available,
                }
            )

    return errors


def _should_block(pos_profile):
    """Check if sale should be blocked for insufficient stock."""
    # First check global ERPNext Stock Settings
    allow_negative = cint(
        frappe.db.get_single_value("Stock Settings", "allow_negative_stock") or 0
    )
    if allow_negative:
        return False

    # Check POS Settings for the specific profile
    if pos_profile:
        # Check if POS Settings allows negative stock
        pos_settings_allow_negative = cint(
            frappe.db.get_value(
                "POS Settings",
                {"pos_profile": pos_profile},
                "allow_negative_stock"
            ) or 0
        )
        if pos_settings_allow_negative:
            return False

        # Try to get custom field (may not exist in vanilla ERPNext)
        block_sale = cint(
            frappe.db.get_value(
                "POS Profile", pos_profile, "posa_block_sale_beyond_available_qty"
            )
            or 1
        )
        return bool(block_sale)

    # Default to blocking if no profile specified
    return True


def _validate_stock_on_invoice(invoice_doc):
    """Validate stock availability before submission."""
    if invoice_doc.doctype == "Sales Invoice" and not cint(
        getattr(invoice_doc, "update_stock", 0)
    ):
        return

    # Mặt hàng nào là hàng quản lý tồn kho phải TRA TỪ DANH MỤC HÀNG.
    #
    # Dòng hàng của hoá đơn KHÔNG có trường `is_stock_item` — trước đây lọc
    # thẳng `d.get("is_stock_item")` nên danh sách cần kiểm tra LUÔN RỖNG và
    # chốt chặn tồn kho chưa từng chạy, dù cấu hình đã bật. Hàng bán quá tồn
    # vẫn submit bình thường, tồn kho âm mà không ai được cảnh báo
    # (PM-TASK-00073: mã 200770042263 tồn 0 vẫn bán tiếp, còn -1).
    ma_hang = [d.item_code for d in invoice_doc.items if d.get("item_code")]
    hang_ton_kho = set()
    if ma_hang:
        hang_ton_kho = {
            row.name
            for row in frappe.get_all(
                "Item",
                filters={"name": ["in", ma_hang], "is_stock_item": 1},
                fields=["name"],
            )
        }

    items_to_check = [
        d.as_dict()
        for d in invoice_doc.items
        if d.get("item_code") in hang_ton_kho
        and not cint(getattr(d, "is_free_item", 0))
        and not cint(getattr(d, "pos_skip_stock_deduction", 0))
    ]

    # Include packed items if present
    if hasattr(invoice_doc, "packed_items"):
        items_to_check.extend([d.as_dict() for d in invoice_doc.packed_items])

    # Check for stock errors
    errors = _collect_stock_errors(items_to_check)

    # Throw error if stock insufficient and blocking is enabled
    if errors and _should_block(invoice_doc.pos_profile):
        frappe.throw(frappe.as_json({"errors": errors}), frappe.ValidationError)


def _auto_set_return_batches(invoice_doc):
    """Assign batch numbers for return invoices without a source invoice.

    When an item requires a batch number, this function allocates the first
    available batch in FIFO order. If no batches exist in the selected
    warehouse, an informative error is raised.
    """
    if not invoice_doc.get("is_return") or invoice_doc.get("return_against"):
        return

    for d in invoice_doc.items:
        if not d.get("item_code") or not d.get("warehouse"):
            continue

        has_batch = frappe.db.get_value("Item", d.item_code, "has_batch_no")
        if has_batch and not d.get("batch_no"):
            batch_list = (
                get_batch_qty(item_code=d.item_code, warehouse=d.warehouse) or []
            )
            batch_list = [b for b in batch_list if flt(b.get("qty")) > 0]

            if batch_list:
                # FIFO: batches are already sorted by posting/expiry in ERPNext
                d.batch_no = batch_list[0].get("batch_no")
            else:
                frappe.throw(
                    _("No batches available in {0} for {1}.").format(
                        d.warehouse, d.item_code
                    )
                )


def _pos_allow_negative_stock(pos_profile):
    if not pos_profile:
        return False
    return cint(
        frappe.db.get_value("POS Settings", {"pos_profile": pos_profile}, "allow_negative_stock") or 0
    )


def _fallback_batch_from_bin_stock(item_code, warehouse, stock_qty_needed, allow_negative=False):
    """When batch ledger is empty but Bin has qty, pick oldest active batch for the item."""
    bin_qty = flt(
        frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty")
    )
    if bin_qty + 1e-9 < flt(stock_qty_needed) and not allow_negative:
        return None

    batch_row = frappe.db.sql(
        """
        SELECT b.name
        FROM `tabBatch` b
        WHERE b.item = %s AND IFNULL(b.disabled, 0) = 0
        ORDER BY IFNULL(b.expiry_date, '9999-12-31') ASC, b.creation ASC
        LIMIT 1
        """,
        item_code,
    )
    if not batch_row:
        return None
    return [{"batch_no": batch_row[0][0], "stock_qty": flt(stock_qty_needed)}]


def _fifo_allocate_batches_for_stock_qty(
    item_code, warehouse, stock_qty_needed, posting_date=None, allow_negative=False
):
    """
    Split stock_qty_needed across batches in ERPNext pick order until covered.

    Uses ``get_auto_batch_nos`` (respects POS reservations) with legacy
    ``get_batch_qty`` as fallback.

    Returns:
        List of dicts [{"batch_no", "stock_qty"}, ...] if fully covered,
        None if insufficient stock.
    """
    if stock_qty_needed <= 1e-9:
        return []

    posting_date = posting_date or nowdate()
    pick_based_on = (
        frappe.db.get_single_value("Stock Settings", "pick_serial_and_batch_based_on") or "FIFO"
    )

    try:
        from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
            get_auto_batch_nos,
        )

        auto_batches = get_auto_batch_nos(
            frappe._dict(
                {
                    "item_code": item_code,
                    "warehouse": warehouse,
                    "qty": flt(stock_qty_needed),
                    "based_on": pick_based_on,
                    "posting_date": posting_date,
                    "posting_time": nowtime(),
                    "ignore_reserved_stock": True,
                }
            )
        )
        if auto_batches:
            out = [
                {"batch_no": b.batch_no, "stock_qty": flt(b.qty)}
                for b in auto_batches
                if b.batch_no and flt(b.qty) > 0
            ]
            allocated = sum(flt(x["stock_qty"]) for x in out)
            if allocated + 1e-6 >= flt(stock_qty_needed):
                return out
    except Exception:
        frappe.log_error(frappe.get_traceback(), "POS FIFO batch (get_auto_batch_nos)")

    batches = get_batch_qty(item_code=item_code, warehouse=warehouse) or []
    batches = [b for b in batches if flt(b.get("qty")) > 1e-9]

    remaining = flt(stock_qty_needed)
    out = []
    for b in batches:
        aq = flt(b.get("qty"))
        if aq <= 0:
            continue
        take = min(aq, remaining)
        if take <= 0:
            continue
        out.append({"batch_no": b.get("batch_no"), "stock_qty": take})
        remaining -= take
        if remaining <= 1e-9:
            return out

    return _fallback_batch_from_bin_stock(
        item_code, warehouse, stock_qty_needed, allow_negative=allow_negative
    )


def _ensure_pos_item_warehouses(invoice_doc, pos_profile=None):
    """Fill missing warehouse on invoice lines (common for free-gift promo rows)."""
    wh = None
    profile = pos_profile or invoice_doc.get("pos_profile")
    if profile:
        wh = frappe.db.get_value("POS Profile", profile, "warehouse")
    if not wh:
        return
    for d in invoice_doc.get("items") or []:
        if d.item_code and not d.get("warehouse"):
            d.warehouse = wh


def _pos_uses_erpnext_auto_batch_bundle(invoice_doc):
    """When enabled, ERPNext auto-picks batch on Stock Ledger Entry — no pre-assign on invoice rows."""
    if not cint(getattr(invoice_doc, "is_pos", 0)):
        return False
    return cint(
        frappe.db.get_single_value(
            "Stock Settings", "auto_create_serial_and_batch_bundle_for_outward"
        )
    )


def _si_item_row_clone_dict(template_row):
    """Copy child row dict for Sales Invoice Item, stripping identity fields."""
    d = template_row.as_dict()
    for k in list(d.keys()):
        ks = str(k)
        if ks.startswith("_"):
            d.pop(k, None)
            continue
        if k in (
            "name",
            "parent",
            "parentfield",
            "creation",
            "modified",
            "modified_by",
            "owner",
            "idx",
            "docstatus",
        ):
            d.pop(k, None)
    return d


def _auto_assign_pos_sale_batches_if_enabled(invoice_doc):
    """
    POS batch-only items usually have no batch on the cart line.

    - When Stock Settings auto-creates outward bundles: skip (ERPNext picks on SLE).
    - Otherwise assign FIFO batches for batch-only items missing ``batch_no``.
    - POS invoices always auto-assign; non-POS only when ``allow_skip_manual_batch_selection``.

    Serial-controlled items still require serial numbers in the POS UI.
    """
    if getattr(invoice_doc, "doctype", None) != "Sales Invoice":
        return

    if invoice_doc.get("is_return"):
        return

    if not cint(getattr(invoice_doc, "update_stock", 0)):
        return

    pos_profile = invoice_doc.get("pos_profile")
    if not pos_profile:
        return

    is_pos = cint(getattr(invoice_doc, "is_pos", 0))

    ps_flags = frappe.db.get_value(
        "POS Settings",
        {"pos_profile": pos_profile},
        ["enabled", "allow_skip_manual_batch_selection"],
        as_dict=True,
    ) or {}

    if not cint(ps_flags.get("enabled")):
        return

    # POS: lines usually have no batch — auto-assign for all batch-only items.
    # Non-POS: only when skip-batch-picker is enabled.
    if not is_pos and not cint(ps_flags.get("allow_skip_manual_batch_selection")):
        return

    _ensure_pos_item_warehouses(invoice_doc, pos_profile)

    inv_qty_prec = frappe.get_precision("Sales Invoice Item", "qty")
    posting_date = invoice_doc.get("posting_date") or nowdate()
    allow_negative = _pos_allow_negative_stock(pos_profile)

    indexes_to_extend = []

    for idx, d in enumerate(invoice_doc.items):
        if not d.item_code or not d.get("warehouse"):
            continue

        if flt(getattr(d, "qty", 0)) <= 0:
            continue

        if d.batch_no:
            continue

        flags = frappe.db.get_value(
            "Item", d.item_code, ["has_batch_no", "has_serial_no"], as_dict=True
        )
        if not flags:
            continue
        if flags.get("has_serial_no"):
            frappe.throw(
                _(
                    "Item {0} requires serial numbers. Skipping manual batch applies "
                    "only to batch-only items; enter serial numbers for this line."
                ).format(frappe.bold(d.item_code))
            )

        if not flags.get("has_batch_no"):
            continue

        cf = flt(d.conversion_factor or 1) or 1

        stock_need = (
            flt(d.stock_qty)
            if getattr(d, "stock_qty", None) not in (None, "")
            else flt(d.qty) * cf
        )

        allocations = _fifo_allocate_batches_for_stock_qty(
            d.item_code,
            d.warehouse,
            stock_need,
            posting_date=posting_date,
            allow_negative=allow_negative,
        )
        if allocations is None:
            if cint(getattr(d, "is_free_item", 0)):
                # Promo gift with no batch stock: keep on invoice, skip stock deduction
                d.pos_skip_stock_deduction = 1
                continue
            bin_qty = frappe.db.get_value(
                "Bin", {"item_code": d.item_code, "warehouse": d.warehouse}, "actual_qty"
            )
            hint = ""
            if flt(bin_qty) >= stock_need:
                hint = _(
                    " Bin shows {0} on hand but batch quantities are not enough — "
                    "check batch stock or enable 'Auto Create Serial and Batch Bundle' in Stock Settings."
                ).format(frappe.bold(flt(bin_qty)))
            frappe.throw(
                _(
                    "Cannot assign batches automatically for {0}: insufficient quantity "
                    "in batches at warehouse {1}.{2}"
                ).format(frappe.bold(d.item_code), frappe.bold(d.warehouse), hint),
                title=_("Batch Allocation"),
            )

        seg_sq_sum = sum(flt(seg["stock_qty"]) for seg in allocations)
        if allocations and abs(seg_sq_sum - stock_need) > 1e-6:
            allocations[-1]["stock_qty"] = flt(
                flt(allocations[-1]["stock_qty"]) + (stock_need - seg_sq_sum)
            )

        original_qty = flt(d.qty)
        inv_segments = []
        accumulated_inv = 0
        last_j = len(allocations) - 1

        for j, seg in enumerate(allocations):
            sq = flt(seg["stock_qty"])

            if j == last_j:
                iq = flt(max(original_qty - accumulated_inv, 0), inv_qty_prec)
            else:
                iq = flt((sq / cf) if cf else sq, inv_qty_prec)
                accumulated_inv = flt(accumulated_inv + iq, inv_qty_prec)

            inv_segments.append(
                {"qty": iq, "stock_qty": sq, "batch_no": seg["batch_no"]}
            )

        if len(inv_segments) == 1:
            seg0 = inv_segments[0]
            d.batch_no = seg0["batch_no"]
            d.stock_qty = seg0["stock_qty"]
            d.qty = seg0["qty"]
            continue

        indexes_to_extend.append((idx, inv_segments))

    for idx, inv_segments in sorted(indexes_to_extend, key=lambda x: -x[0]):
        row = invoice_doc.items[idx]

        seg0 = inv_segments[0]
        row.batch_no = seg0["batch_no"]
        row.stock_qty = seg0["stock_qty"]
        row.qty = seg0["qty"]

        for seg in inv_segments[1:]:
            clone = _si_item_row_clone_dict(row)
            clone["batch_no"] = seg["batch_no"]
            clone["qty"] = seg["qty"]
            clone["stock_qty"] = seg["stock_qty"]
            invoice_doc.append("items", clone)


# ==========================================
# Validation Functions
# ==========================================


@frappe.whitelist()
def validate_cart_items(items, pos_profile=None):
    """Validate cart items for available stock.

    Returns a list of item dicts where requested quantity exceeds availability.
    This can be used on the front-end for pre-submission checks.
    """
    if isinstance(items, str):
        items = json.loads(items)

    if pos_profile and not frappe.db.exists("POS Profile", pos_profile):
        pos_profile = None

    if not _should_block(pos_profile):
        return []

    errors = _collect_stock_errors(items)
    if not errors:
        return []

    return errors


@frappe.whitelist()
def validate_return_items(original_invoice_name, return_items, doctype="Sales Invoice"):
    """Ensure that return items do not exceed the quantity from the original invoice.
    Also validates return time frame based on POS Settings.

    Uses query builder for parameterized queries. Fetches invoice details, original
    item quantities, and already-returned quantities in 3 queries total.
    """
    from frappe.utils import date_diff, getdate
    from frappe.query_builder.functions import Sum, Abs

    if isinstance(return_items, str):
        return_items = json.loads(return_items)

    # Fetch invoice pos_profile and posting_date for validation
    si = frappe.qb.DocType(doctype)
    invoice_data = (
        frappe.qb.from_(si)
        .select(si.pos_profile, si.posting_date)
        .where(si.name == original_invoice_name)
    ).run(as_dict=True)

    if not invoice_data:
        return {"valid": False, "message": _("Invoice {0} not found").format(original_invoice_name)}

    invoice_info = invoice_data[0]

    # Check return validity period from POS Settings
    if invoice_info.pos_profile:
        return_validity_days = cint(
            frappe.db.get_value(
                "POS Settings",
                {"pos_profile": invoice_info.pos_profile},
                "return_validity_days"
            ) or 0
        )

        if return_validity_days > 0:
            days_since_invoice = date_diff(getdate(nowdate()), getdate(invoice_info.posting_date))
            if days_since_invoice > return_validity_days:
                return {
                    "valid": False,
                    "message": _(
                        "Return period has expired. Invoice {0} was created {1} days ago. "
                        "Returns are only allowed within {2} days of purchase."
                    ).format(original_invoice_name, days_since_invoice, return_validity_days),
                }

    # Aggregate original item quantities by item_code
    si_item = frappe.qb.DocType(f"{doctype} Item")
    original_items = (
        frappe.qb.from_(si_item)
        .select(si_item.item_code, Sum(si_item.qty).as_("total_qty"))
        .where(si_item.parent == original_invoice_name)
        .groupby(si_item.item_code)
    ).run(as_dict=True)

    original_item_qty = {item.item_code: flt(item.total_qty) for item in original_items}

    # Aggregate quantities already returned from previous return invoices
    ret_si = frappe.qb.DocType(doctype)
    ret_item = frappe.qb.DocType(f"{doctype} Item")

    returned_qty_data = (
        frappe.qb.from_(ret_si)
        .inner_join(ret_item).on(ret_item.parent == ret_si.name)
        .select(ret_item.item_code, Sum(Abs(ret_item.qty)).as_("returned_qty"))
        .where(
            (ret_si.return_against == original_invoice_name)
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .groupby(ret_item.item_code)
    ).run(as_dict=True)

    # Subtract returned quantities
    for row in returned_qty_data:
        if row.item_code in original_item_qty:
            original_item_qty[row.item_code] -= flt(row.returned_qty)

    # Validate new return items
    for item in return_items:
        item_code = item.get("item_code")
        return_qty = abs(flt(item.get("qty", 0)))
        remaining = original_item_qty.get(item_code, 0)
        if return_qty > remaining:
            return {
                "valid": False,
                "message": _(
                    "You are trying to return more quantity for item {0} than was sold."
                ).format(item_code),
            }

    # Validate free item return requirement (Option A)
    if frappe.db.exists(f"{doctype} Item", {"parent": original_invoice_name, "is_free_item": 1}):
        result = _check_free_item_return_requirement(original_invoice_name, return_items, doctype)
        if result:
            return result

    return {"valid": True}


def _set_applied_pos_coupons(invoice_doc, coupon, coupon_discount_amount=None):
    """Record the POS Coupon used on the invoice in the custom_pos_coupons child table.

    The discount itself is already carried by the invoice's discount_amount; this table
    only makes visible WHICH coupon produced it and how much of the discount it accounts
    for, so the value can be reported on without re-deriving it from the coupon config.

    Args:
        invoice_doc: The Sales Invoice document being saved
        coupon: The validated POS Coupon document (from check_coupon_code)
        coupon_discount_amount: Amount the POS UI actually discounted for this coupon.
            Falls back to recomputing from the coupon config when not supplied.
    """
    if not coupon or not invoice_doc.meta.get_field("custom_pos_coupons"):
        return

    amount = flt(coupon_discount_amount)
    if amount <= 0:
        # No amount from the client — recompute from the coupon config so the row is
        # never silently zero. net_total is the base for "Net Total" coupons.
        from pos_next.pos_next.doctype.pos_coupon.pos_coupon import apply_coupon_discount

        result = apply_coupon_discount(
            coupon,
            flt(invoice_doc.get("total")),
            flt(invoice_doc.get("net_total")) or flt(invoice_doc.get("total")),
        )
        if result.get("valid"):
            amount = flt(result.get("discount"))

    invoice_doc.set("custom_pos_coupons", [])
    invoice_doc.append(
        "custom_pos_coupons",
        {
            "coupon": coupon.name,
            "coupon_code": coupon.coupon_code,
            "discount_type": coupon.discount_type,
            "discount_percentage": flt(coupon.discount_percentage),
            "discount_amount": amount,
        },
    )


# ==========================================
# Invoice Management (Two-Step Flow)
# ==========================================


@frappe.whitelist()
def update_invoice(data):
    """Create or update invoice draft (Step 1)."""
    try:
        data = json.loads(data) if isinstance(data, str) else data

        pos_profile = data.get("pos_profile")
        doctype = data.get("doctype", "Sales Invoice")

        # Ensure the document type is set
        data.setdefault("doctype", doctype)

        # Normalize pricing_rules before document creation
        standardize_pricing_rules(data.get("items"))

        # The POS re-sends the draft of a failed try by name (PM-TASK-00442)
        if data.get("name"):
            docstatus = frappe.db.get_value(doctype, data.get("name"), "docstatus")
            if docstatus == 1:
                # Step 2 of that try went through, only its reply was lost
                return frappe.get_doc(doctype, data.get("name")).as_dict()
            if docstatus is None or docstatus == 2:
                data.pop("name")

        # Create or update invoice
        if data.get("name"):
            invoice_doc = frappe.get_doc(doctype, data.get("name"))
            invoice_doc.update(data)
        else:
            invoice_doc = frappe.get_doc(data)

        pos_profile_doc = None
        if pos_profile:
            try:
                pos_profile_doc = frappe.get_cached_doc("POS Profile", pos_profile)
            except Exception:
                frappe.throw(_("Unable to load POS Profile {0}").format(pos_profile))

            invoice_doc.pos_profile = pos_profile

            if pos_profile_doc:
                if pos_profile_doc.company and not invoice_doc.get("company"):
                    invoice_doc.company = pos_profile_doc.company
                if pos_profile_doc.currency and not invoice_doc.get("currency"):
                    invoice_doc.currency = pos_profile_doc.currency

                # Copy accounting dimensions from POS Profile
                if hasattr(pos_profile_doc, "branch") and pos_profile_doc.branch:
                    invoice_doc.branch = pos_profile_doc.branch
                    # Also set branch on all items for GL entries
                    for item in invoice_doc.get("items", []):
                        item.branch = pos_profile_doc.branch

        company = invoice_doc.get("company") or (
            pos_profile_doc.company if pos_profile_doc else None
        )

        if company and invoice_doc.get("payments") and doctype == "Sales Invoice":
            for payment in invoice_doc.payments:
                mode_of_payment = payment.get("mode_of_payment") if isinstance(payment, dict) else payment.mode_of_payment
                if not mode_of_payment:
                    continue
                existing_account = payment.get("account") if isinstance(payment, dict) else payment.account
                if existing_account:
                    continue
                try:
                    account_info = get_payment_account(mode_of_payment, company)
                    if account_info:
                        account = account_info.get("account")
                        if isinstance(payment, dict):
                            payment["account"] = account
                        else:
                            payment.account = account
                except Exception as e:
                    frappe.log_error(
                        f"Failed to get payment account for {mode_of_payment}: {e}",
                        "Payment Account Lookup",
                    )

        # Validate return items if this is a return invoice
        if (data.get("is_return") or invoice_doc.get("is_return")) and invoice_doc.get(
            "return_against"
        ):
            validation = validate_return_items(
                invoice_doc.return_against,
                [d.as_dict() for d in invoice_doc.items],
                doctype=invoice_doc.doctype,
            )
            if not validation.get("valid"):
                frappe.throw(validation.get("message"))

        # Ensure customer exists
        customer_name = invoice_doc.get("customer")
        if customer_name and not frappe.db.exists("Customer", customer_name):
            try:
                cust = frappe.get_doc(
                    {
                        "doctype": "Customer",
                        "customer_name": customer_name,
                        "customer_type": "Individual",
                    }
                )
                cust.flags.ignore_permissions = True
                cust.flags.pos_profile = pos_profile
                # territory/customer_group filled by
                # pos_next.api.customers.set_default_territory_and_customer_group
                # (before_insert hook) - avoids hardcoding a literal like "All
                # Territories" that may not exist as a real record on every site.
                cust.insert()
                invoice_doc.customer = cust.name
                invoice_doc.customer_name = cust.customer_name
            except Exception as e:
                frappe.log_error(f"Failed to create customer {customer_name}: {e}")
                frappe.throw(
                    _("Could not create Customer from POS: {0}. Please choose another customer or fix naming.")
                    .format(str(e))
                )

        # set_missing_values → set_pos_fields expects Customer to exist (ERPNext unpacks get_value result)
        if invoice_doc.get("customer") and not frappe.db.exists("Customer", invoice_doc.customer):
            frappe.throw(
                _("Invalid Customer link on invoice: {0}. Open Customer master or re-select customer on POS.")
                .format(invoice_doc.customer)
            )

        # ========================================================================
        # DISCOUNT CALCULATION - CRITICAL LOGIC
        # ========================================================================
        # Frontend sends: rate (discounted), price_list_rate (original), discount_percentage
        # Priority: Trust frontend's price_list_rate if provided (avoids rounding errors)
        # Fallback: Reverse-calculate price_list_rate from rate and discount_percentage
        #
        # Formula: rate = price_list_rate * (1 - discount_percentage/100)
        # Reverse: price_list_rate = rate / (1 - discount_percentage/100)
        # ========================================================================
        for item in invoice_doc.get("items", []):
            item_rate = flt(item.rate or 0)
            discount_pct = flt(item.discount_percentage or 0)
            frontend_price_list_rate = flt(item.get("price_list_rate") or 0)

            # Trust frontend's price_list_rate if provided and valid
            if frontend_price_list_rate > 0:
                item.price_list_rate = frontend_price_list_rate
            # Fallback: reverse-calculate if discount exists but no price_list_rate
            elif discount_pct > 0 and discount_pct < 100 and item_rate > 0:
                item.price_list_rate = flt(item_rate / (1 - discount_pct / 100), 2)
            else:
                # No discount or price_list_rate - use rate as is
                item.price_list_rate = item_rate

            # Ensure price_list_rate is never less than rate (data integrity)
            if flt(item.price_list_rate) < item_rate:
                item.price_list_rate = item_rate

            # IMPORTANT: Keep the rate from frontend (do NOT set to 0)
            # ERPNext will recalculate if needed, but preserving frontend rate
            # prevents rounding issues and ensures UI matches invoice

            # Convert pricing_rules from list to comma-separated string
            # ERPNext expects pricing_rules as a string, not a list
            pricing_rules = item.get("pricing_rules")
            if pricing_rules:
                if isinstance(pricing_rules, list):
                    item.pricing_rules = ",".join(str(r) for r in pricing_rules)
                elif isinstance(pricing_rules, str) and pricing_rules.startswith("["):
                    # Handle JSON string representation of list
                    try:
                        rules_list = json.loads(pricing_rules)
                        if isinstance(rules_list, list):
                            item.pricing_rules = ",".join(str(r) for r in rules_list)
                    except (json.JSONDecodeError, TypeError):
                        # Keep original value - malformed JSON will be handled by standardize_pricing_rules
                        item.pricing_rules = ""

        # Save transaction pricing rule (for KM reclaim on return)
        transaction_pricing_rule = data.get("posa_transaction_pricing_rule")
        if transaction_pricing_rule and frappe.db.has_column("Sales Invoice", "posa_transaction_pricing_rule"):
            invoice_doc.posa_transaction_pricing_rule = transaction_pricing_rule

        # Set invoice flags BEFORE calculations
        if doctype == "Sales Invoice":
            invoice_doc.is_pos = 1
            invoice_doc.update_stock = 1

        if not invoice_doc.get("posting_date"):
            invoice_doc.posting_date = nowdate()

        # ========================================================================
        # ROUNDING CONFIGURATION
        # ========================================================================
        # ERPNext: disable_rounded_total is on POS Profile (not POS Settings).
        # When 0: rounded totals; when 1: exact grand total.
        # ========================================================================
        disable_rounded = 1  # Default: disable rounding for POS (show exact amounts)

        if pos_profile:
            try:
                pos_settings_value = frappe.db.get_value(
                    "POS Profile",
                    pos_profile,
                    "disable_rounded_total",
                )
                if pos_settings_value is not None:
                    disable_rounded = cint(pos_settings_value)
            except Exception as e:
                # Log error but continue with default
                frappe.log_error(f"Error loading rounding setting: {str(e)}", "POS Invoice Creation")

        invoice_doc.disable_rounded_total = disable_rounded

        # Snapshot POS's rate/discount_amount before set_missing_values()
        # below can corrupt them; restored by the "validate" doc-event hook
        # (see sales_invoice_hooks.py for why).
        from pos_next.api.sales_invoice_hooks import capture_pos_authoritative_discounts
        from pos_next.controllers.python.sales_invoice import apply_selling_item_tax_templates
        capture_pos_authoritative_discounts(invoice_doc)

        # Populate missing fields (company, currency, accounts, etc.)
        invoice_doc.set_missing_values()

        # set_missing_values() chép ignore_pricing_rule từ POS Profile, đè giá trị bên gọi
        # gửi lên. Đổi hàng (pos_next.api.exchange_ha_vang) phải tắt KM tự áp: món mới
        # hưởng cách giảm của món trả lúc mua, không phải KM hôm nay (đo: món 8.990.000
        # giảm 30% theo món trả bị ERPNext giảm thêm 10% → thu thiếu 629.300). Chỉ khi
        # bên gọi CHỦ ĐỘNG gửi 1 mới giữ lại.
        if cint(data.get("ignore_pricing_rule")):
            invoice_doc.ignore_pricing_rule = 1

        # Dựng bảng `taxes` TRƯỚC khi tính tổng. ERPNext bỏ qua bước này khi
        # is_pos=1, nên chỗ duy nhất dựng nó là apply_selling_item_tax_templates()
        # — mà hàm đó chạy ở doc_event `before_validate`, tức MÃI SAU lời gọi
        # calculate_taxes_and_totals() ngay dưới đây.
        #
        # Thiếu nó thì lần tính này thấy một hoá đơn KHÔNG THUẾ: grand_total
        # bằng đúng net_total. Với PHIẾU TRẢ, ERPNext so tổng thanh toán
        # (-528.000, đã gồm thuế) với grand_total tạm (-480.000) ra
        # pending = +48.000 > 0, và set_total_amount_to_default_mop() XOÁ SẠCH
        # bảng payments rồi thay bằng đúng một dòng 48.000. Khối "ensure
        # payments are negative" bên dưới lật thành -48.000.
        # Hậu quả: tiền hoàn 480.000 biến mất, treo công nợ 480.000 trên CẢ
        # phiếu trả lẫn đơn gốc, trong khi thu ngân đã đưa khách đủ tiền.
        # Dính mọi phiếu trả của hoá đơn có thuế.
        #
        # Hàm này idempotent (`if doc.get("taxes"): return`), nên lần chạy lại
        # ở before_validate không dựng chồng.
        apply_selling_item_tax_templates(invoice_doc)

        # Calculate totals and apply discounts (with rounding disabled)
        invoice_doc.calculate_taxes_and_totals()
        if invoice_doc.grand_total is None:
            invoice_doc.grand_total = 0.0
        if invoice_doc.base_grand_total is None:
            invoice_doc.base_grand_total = 0.0

        # Set accounts for payment methods before saving
        for payment in invoice_doc.payments:
            mode_of_payment = (
                payment.get("mode_of_payment")
                if isinstance(payment, dict)
                else payment.mode_of_payment
            )
            if not mode_of_payment:
                continue
            existing_account = (
                payment.get("account") if isinstance(payment, dict) else payment.account
            )
            if existing_account:
                continue
            try:
                account_info = get_payment_account(mode_of_payment, invoice_doc.company)
                if account_info:
                    account = account_info.get("account")
                    if isinstance(payment, dict):
                        payment["account"] = account
                    else:
                        payment.account = account
            except Exception as e:
                frappe.log_error(
                    f"Failed to get payment account for {mode_of_payment}: {e}",
                    "Payment Account Lookup",
                )

        # For return invoices, ensure payments are negative
        if invoice_doc.get("is_return"):
            # Return handling is primarily for Sales Invoice
            if doctype == "Sales Invoice" and invoice_doc.get("payments"):
                for payment in invoice_doc.payments:
                    payment.amount = -abs(payment.amount)
                    if payment.base_amount:
                        payment.base_amount = -abs(payment.base_amount)

                invoice_doc.paid_amount = flt(sum(p.amount for p in invoice_doc.payments))
                invoice_doc.base_paid_amount = flt(
                    sum(p.base_amount or 0 for p in invoice_doc.payments)
                )

        # Validate and track POS Coupon if coupon_code is provided
        coupon_code = data.get("coupon_code")
        if coupon_code:
            # Validate POS Coupon exists and is valid
            if frappe.db.table_exists("POS Coupon"):
                from pos_next.pos_next.doctype.pos_coupon.pos_coupon import check_coupon_code

                coupon_result = check_coupon_code(
                    coupon_code,
                    customer=invoice_doc.customer,
                    company=invoice_doc.company
                )

                if not coupon_result or not coupon_result.get("valid"):
                    error_msg = coupon_result.get("msg", "Invalid coupon code") if coupon_result else "Invalid coupon code"
                    frappe.throw(_(error_msg))

                # Store coupon code on invoice for tracking
                invoice_doc.coupon_code = coupon_code

                _set_applied_pos_coupons(
                    invoice_doc,
                    coupon_result.get("coupon"),
                    data.get("coupon_discount_amount"),
                )

        # Assign FIFO batches before save (includes free-gift lines without batch)
        if doctype == "Sales Invoice":
            _ensure_pos_item_warehouses(invoice_doc, pos_profile)
            _auto_assign_pos_sale_batches_if_enabled(invoice_doc)

        # Save as draft
        invoice_doc.flags.ignore_permissions = True
        frappe.flags.ignore_account_permission = True
        invoice_doc.docstatus = 0
        invoice_doc.save()

        return invoice_doc.as_dict()
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Update Invoice Error")
        raise


PENDING_TIMEOUT_MINUTES = 5  # Pending records older than this are considered stale


def _is_pending_expired(modified_time):
    """Check if a pending record has expired based on modified time."""
    if not modified_time:
        return True  # No timestamp means treat as expired
    age_minutes = (frappe.utils.now_datetime() - modified_time).total_seconds() / 60
    return age_minutes > PENDING_TIMEOUT_MINUTES


def _reuse_sync_record(sync_record_name):
    """Reset an existing sync record to Pending status for retry."""
    sync_doc = frappe.get_doc("Offline Invoice Sync", sync_record_name)
    sync_doc.status = "Pending"
    sync_doc.synced_at = None
    sync_doc.flags.ignore_permissions = True
    sync_doc.save()
    return {"already_synced": False, "sync_record_name": sync_record_name}


def _ensure_offline_uniqueness(offline_id, pos_profile=None, customer=None):
    """
    Ensure offline invoice uniqueness with race condition protection.

    Uses a reservation pattern:
    1. Check if a sync record exists (with row-level lock)
    2. If synced with valid invoice, return existing invoice
    3. If synced but invoice deleted/invalid, allow retry
    4. If pending but expired (>5 min), allow retry
    5. If pending and active, reject (another request processing)
    6. If failed, allow retry
    7. If not exists, create pending reservation

    Args:
        offline_id: The unique offline ID from the client
        pos_profile: POS Profile name
        customer: Customer name

    Returns:
        dict with:
        - already_synced (bool): True if invoice was already synced
        - invoice_data (dict): Existing invoice data if already_synced
        - sync_record_name (str): Name of the sync record for this attempt
    """
    # Acquire row-level lock to prevent race conditions
    existing_sync = frappe.db.get_value(
        "Offline Invoice Sync",
        {"offline_id": offline_id},
        ["name", "sales_invoice", "status", "modified"],
        as_dict=True,
        for_update=True
    )

    if existing_sync:
        sync_status = existing_sync.get("status")
        sync_record_name = existing_sync.name

        # Handle Pending status
        if sync_status == "Pending":
            if _is_pending_expired(existing_sync.get("modified")):
                # Expired pending - allow retry
                return _reuse_sync_record(sync_record_name)
            else:
                # Active pending - reject with specific error code
                frappe.throw(
                    _("This invoice is currently being processed. Please wait."),
                    exc=frappe.ValidationError,
                    title="SYNC_IN_PROGRESS"
                )

        # Handle Failed status - allow retry
        if sync_status == "Failed":
            return _reuse_sync_record(sync_record_name)

        # Handle Synced status - verify invoice still valid
        if sync_status == "Synced" and existing_sync.sales_invoice:
            if frappe.db.exists("Sales Invoice", existing_sync.sales_invoice):
                existing_invoice = frappe.get_doc("Sales Invoice", existing_sync.sales_invoice)
                if existing_invoice.docstatus == 1:
                    return {
                        "already_synced": True,
                        "invoice_data": {
                            "name": existing_invoice.name,
                            "status": existing_invoice.docstatus,
                            "grand_total": existing_invoice.grand_total,
                            "total": existing_invoice.total,
                            "net_total": existing_invoice.net_total,
                            "outstanding_amount": getattr(existing_invoice, "outstanding_amount", 0),
                            "paid_amount": getattr(existing_invoice, "paid_amount", 0),
                            "change_amount": getattr(existing_invoice, "change_amount", 0),
                            "duplicate_prevented": True,
                            "offline_id": offline_id,
                        }
                    }
                if existing_invoice.docstatus == 0:
                    # Held as a draft as a likely resale (PM-TASK-00451): sending it
                    # again must not make a second draft.
                    return {
                        "already_synced": True,
                        "invoice_data": _ket_qua_giu_nhap(existing_invoice, offline_id),
                    }

            # Synced record points to deleted/invalid invoice - allow retry
            return _reuse_sync_record(sync_record_name)

        # Unknown status or synced without invoice - allow retry
        return _reuse_sync_record(sync_record_name)

    # No existing record - create pending reservation
    try:
        pending_sync = frappe.get_doc({
            "doctype": "Offline Invoice Sync",
            "offline_id": offline_id,
            "sales_invoice": "",
            "pos_profile": pos_profile,
            "customer": customer,
            "status": "Pending",
        })
        pending_sync.flags.ignore_permissions = True
        pending_sync.insert()

        return {
            "already_synced": False,
            "sync_record_name": pending_sync.name
        }
    except frappe.DuplicateEntryError:
        # Race condition: another request just created the record
        # Retry the check to get the new record
        return _ensure_offline_uniqueness(offline_id, pos_profile, customer)


def _complete_offline_sync(sync_record_name, invoice_name):
    """
    Mark an offline sync record as completed after successful invoice submission.

    Args:
        sync_record_name: Name of the Offline Invoice Sync record
        invoice_name: Name of the submitted Sales Invoice
    """
    if not sync_record_name:
        return

    try:
        sync_doc = frappe.get_doc("Offline Invoice Sync", sync_record_name)
        sync_doc.sales_invoice = invoice_name
        sync_doc.status = "Synced"
        sync_doc.synced_at = frappe.utils.now_datetime()
        sync_doc.flags.ignore_permissions = True
        sync_doc.save()
    except Exception as error:
        frappe.log_error(
            title="Offline Sync Completion Error",
            message=f"Failed to complete sync record {sync_record_name} for invoice {invoice_name}: {str(error)}"
        )


def _cleanup_failed_sync(sync_record_name):
    """
    Mark a sync record as failed when invoice submission fails.

    Instead of deleting, we mark as 'failed' to:
    1. Preserve audit trail of sync attempts
    2. Allow manual investigation of failures
    3. Enable retry logic based on failure count

    Args:
        sync_record_name: Name of the Offline Invoice Sync record
    """
    if not sync_record_name:
        return

    try:
        sync_doc = frappe.get_doc("Offline Invoice Sync", sync_record_name)
        sync_doc.status = "Failed"
        sync_doc.synced_at = frappe.utils.now_datetime()
        sync_doc.flags.ignore_permissions = True
        sync_doc.save()
    except Exception as error:
        frappe.log_error(
            title="Offline Sync Cleanup Error",
            message=f"Failed to mark sync record {sync_record_name} as failed: {str(error)}"
        )


@frappe.whitelist()
def check_offline_invoice_synced(offline_id):
    """
    Check if an offline invoice has already been synced.

    This endpoint is called by the frontend before attempting to sync
    an offline invoice, preventing duplicate submissions.

    Args:
        offline_id: The unique offline ID to check

    Returns:
        dict with 'synced' (bool) and 'sales_invoice' (str or None)
    """
    from pos_next.pos_next.doctype.offline_invoice_sync.offline_invoice_sync import (
        OfflineInvoiceSync,
    )

    result = OfflineInvoiceSync.is_synced(offline_id)

    # Defensive check - ensure result is a dict
    if not result or not isinstance(result, dict):
        return {"synced": False, "sales_invoice": None}

    # Additionally verify the sales invoice still exists and is submitted
    if result.get("synced") and result.get("sales_invoice"):
        if frappe.db.exists("Sales Invoice", result["sales_invoice"]):
            docstatus = frappe.db.get_value(
                "Sales Invoice", result["sales_invoice"], "docstatus"
            )
            if docstatus == 1:  # Submitted
                return result

        # Invoice was deleted or not submitted, clear the sync record
        return {"synced": False, "sales_invoice": None}

    return result


def submit_pos_invoice_for_bank_transfer(invoice_name):
    """
    Submit a draft POS Sales Invoice before recording a bank transfer.
    Uses the same preparation as submit_invoice (payment accounts, FIFO batches, stock check).
    """
    invoice_doc = frappe.get_doc("Sales Invoice", invoice_name)
    if invoice_doc.docstatus != 0:
        return invoice_doc

    invoice_doc.update_stock = 1
    pos_profile = invoice_doc.get("pos_profile")

    if invoice_doc.get("payments"):
        for payment in invoice_doc.payments:
            if payment.mode_of_payment and not payment.account:
                account_info = get_payment_account(payment.mode_of_payment, invoice_doc.company)
                if account_info:
                    payment.account = account_info.get("account")

    if pos_profile and not invoice_doc.get("branch"):
        try:
            pos_profile_doc = frappe.get_cached_doc("POS Profile", pos_profile)
            if hasattr(pos_profile_doc, "branch") and pos_profile_doc.branch:
                invoice_doc.branch = pos_profile_doc.branch
                for item in invoice_doc.get("items", []):
                    if not item.get("branch"):
                        item.branch = pos_profile_doc.branch
        except Exception as e:
            frappe.log_error(
                f"Failed to set branch from POS Profile {pos_profile}: {e}",
                "POS Profile Branch",
            )

    _auto_set_return_batches(invoice_doc)
    _ensure_pos_item_warehouses(invoice_doc, invoice_doc.get("pos_profile"))
    _auto_assign_pos_sale_batches_if_enabled(invoice_doc)

    pos_settings_allow_negative = False
    if pos_profile:
        pos_settings_allow_negative = cint(
            frappe.db.get_value(
                "POS Settings",
                {"pos_profile": pos_profile},
                "allow_negative_stock",
            )
            or 0
        )
    if not pos_settings_allow_negative:
        _validate_stock_on_invoice(invoice_doc)

    invoice_doc.flags.ignore_permissions = True
    frappe.flags.ignore_account_permission = True
    invoice_doc.save()
    invoice_doc.submit()
    return invoice_doc


@frappe.whitelist()
def submit_invoice(invoice=None, data=None):
    """Submit the invoice (Step 2)."""
    # Handle different calling conventions
    if invoice is None:
        if data:
            # Check if data is a JSON string containing both params
            data_parsed = json.loads(data) if isinstance(data, str) else data

            # frappe-ui might send all params nested in data
            if isinstance(data_parsed, dict):
                if "invoice" in data_parsed:
                    invoice = data_parsed.get("invoice")
                    data = data_parsed.get("data", {})
                elif "name" in data_parsed or "doctype" in data_parsed:
                    # Data itself might be the invoice
                    invoice = data_parsed
                    data = {}
                else:
                    frappe.throw(
                        _("Missing invoice parameter. Received data: {0}").format(
                            json.dumps(data_parsed, default=str)
                        )
                    )
            else:
                frappe.throw(_("Missing invoice parameter"))
        else:
            frappe.throw(_("Both invoice and data parameters are missing"))

    # Parse JSON strings if needed
    if isinstance(data, str):
        data = json.loads(data) if data and data != "{}" else {}
    if isinstance(invoice, str):
        invoice = json.loads(invoice)

    # Ensure invoice and data are dicts
    if not isinstance(invoice, dict):
        frappe.throw(_("Invalid invoice format"))
        return  # Never reached, but helps type checker
    if not isinstance(data, dict):
        data = {}

    pos_profile = invoice.get("pos_profile")
    doctype = invoice.get("doctype", "Sales Invoice")

    # Normalize pricing_rules before processing
    standardize_pricing_rules(invoice.get("items"))

    # ========================================================================
    # OFFLINE INVOICE DEDUPLICATION
    # ========================================================================
    # Prevents duplicate invoice creation when the same offline invoice is
    # submitted multiple times (e.g., network retry, multiple tabs).
    # Uses a reservation pattern: create a "pending" record first, then
    # update to "synced" after successful submission.
    # ========================================================================
    offline_id = invoice.get("offline_id") or data.get("offline_id")
    sync_record_name = None

    if offline_id:
        dedup_result = _ensure_offline_uniqueness(
            offline_id=offline_id,
            pos_profile=pos_profile,
            customer=invoice.get("customer")
        )

        if dedup_result and dedup_result.get("already_synced"):
            # Invoice was already synced - return the existing invoice details
            return dedup_result.get("invoice_data", {})

        # Store the sync record name for later update
        sync_record_name = dedup_result.get("sync_record_name") if dedup_result else None

    # Track whether invoice was successfully submitted
    invoice_submitted = False
    giu_nhap = False

    try:
        invoice_name = invoice.get("name")

        # Get or create invoice
        if not invoice_name or not frappe.db.exists(doctype, invoice_name):
            created = update_invoice(json.dumps(invoice))
            if not created or not isinstance(created, dict):
                frappe.throw(_("Failed to create invoice draft"))
            invoice_name = created.get("name")
            if not invoice_name:
                frappe.throw(_("Failed to get invoice name from draft"))
            invoice_doc = frappe.get_doc(doctype, invoice_name)
        else:
            invoice_doc = frappe.get_doc(doctype, invoice_name)
            if invoice_doc.docstatus == 1:
                invoice_submitted = True
                return {
                    "name": invoice_doc.name,
                    "status": invoice_doc.docstatus,
                    "grand_total": invoice_doc.grand_total,
                    "total": invoice_doc.total,
                    "net_total": invoice_doc.net_total,
                    "outstanding_amount": getattr(invoice_doc, "outstanding_amount", 0),
                    "paid_amount": getattr(invoice_doc, "paid_amount", 0),
                    "change_amount": getattr(invoice_doc, "change_amount", 0),
                }
            invoice_doc.update(invoice)

        # Ensure update_stock is set for Sales Invoice
        if doctype == "Sales Invoice":
            invoice_doc.update_stock = 1

        # Offline sale (PM-TASK-00451): book it at the time it was rung up, and
        # hold it as a paid draft when the till already re-rang the same sale.
        # Decided before the coupon below is counted: a held sale may be deleted.
        ban_luc = None
        giong = []
        if offline_id and not invoice_doc.get("is_return"):
            ban_luc = _dat_gio_ban_offline(
                invoice_doc, invoice.get("offline_sold_ago_ms"), invoice.get("offline_sold_at")
            )
            # Without a sale time (a till still on the old build) there is no
            # "after" to compare against. Only a fully paid sale can be held:
            # anything else would be a draft no screen lists and cleanup deletes.
            if ban_luc and _la_nhap_da_thu_du(invoice_doc):
                giong = _hoa_don_giong(invoice_doc, tu_luc=ban_luc)

        # For return invoices, set update_outstanding_for_self = 0
        # This ensures the GL entry's against_voucher points to the original invoice,
        # which properly reduces the original invoice's outstanding amount and
        # sets its status to "Credit Note Issued"
        if invoice_doc.get("is_return") and invoice_doc.get("return_against"):
            invoice_doc.update_outstanding_for_self = 0

        # Copy accounting dimensions from POS Profile if not already set
        if pos_profile and not invoice_doc.get("branch"):
            try:
                pos_profile_doc = frappe.get_cached_doc("POS Profile", pos_profile)
                if hasattr(pos_profile_doc, "branch") and pos_profile_doc.branch:
                    invoice_doc.branch = pos_profile_doc.branch
                    # Also set branch on all items for GL entries
                    for item in invoice_doc.get("items", []):
                        if not item.get("branch"):
                            item.branch = pos_profile_doc.branch
            except Exception as e:
                # Branch is optional, log and continue
                frappe.log_error(
                    f"Failed to set branch from POS Profile {pos_profile}: {e}",
                    "POS Profile Branch"
                )

        # Set accounts for all payment methods before saving
        if doctype == "Sales Invoice" and hasattr(invoice_doc, "payments"):
            for payment in invoice_doc.payments:
                if payment.mode_of_payment:
                    account_info = get_payment_account(
                        payment.mode_of_payment, invoice_doc.company
                    )
                    if account_info:
                        payment.account = account_info.get("account")

        # Handle sales team (multiple sales persons)
        sales_team_data = invoice.get("sales_team") or data.get("sales_team")
        if sales_team_data and isinstance(sales_team_data, list):
            # Clear existing sales team entries
            invoice_doc.sales_team = []

            # Add new sales team entries
            for member in sales_team_data:
                if member and isinstance(member, dict):
                    invoice_doc.append("sales_team", {
                        "sales_person": member.get("sales_person"),
                        "allocated_percentage": member.get("allocated_percentage", 0),
                    })

        # Handle POS Coupon if coupon_code is provided
        coupon_code = invoice.get("coupon_code") or data.get("coupon_code")
        if coupon_code and not giong:
            # Increment usage counter for POS Coupon
            if frappe.db.table_exists("POS Coupon"):
                try:
                    from pos_next.pos_next.doctype.pos_coupon.pos_coupon import increment_coupon_usage
                    increment_coupon_usage(coupon_code)
                except Exception as e:
                    frappe.log_error(
                        title="Failed to increment coupon usage",
                        message=f"Coupon: {coupon_code}, Error: {str(e)}"
                    )

        # Auto-set batch numbers for returns
        _auto_set_return_batches(invoice_doc)

        # POS: auto FIFO batch for lines without batch (incl. free gifts)
        _ensure_pos_item_warehouses(invoice_doc, pos_profile)
        _auto_assign_pos_sale_batches_if_enabled(invoice_doc)

        # Handle write-off amount if provided
        write_off_amount = flt(data.get("write_off_amount") or invoice.get("write_off_amount") or 0)
        if write_off_amount > 0 and doctype == "Sales Invoice":
            # Get write-off account and cost center from POS Profile
            if pos_profile:
                try:
                    pos_profile_doc = frappe.get_cached_doc("POS Profile", pos_profile)
                    write_off_account = (
                        data.get("write_off_account")
                        or invoice.get("write_off_account")
                        or pos_profile_doc.write_off_account
                    )
                    write_off_cost_center = (
                        data.get("write_off_cost_center")
                        or invoice.get("write_off_cost_center")
                        or pos_profile_doc.write_off_cost_center
                    )
                    write_off_limit = flt(pos_profile_doc.write_off_limit or 0)

                    # Validate write-off amount is within limit
                    if write_off_limit > 0 and write_off_amount > write_off_limit:
                        frappe.throw(
                            _("Write-off amount {0} exceeds limit {1}").format(
                                write_off_amount, write_off_limit
                            )
                        )

                    # Set write-off fields on invoice
                    if write_off_account:
                        invoice_doc.write_off_account = write_off_account
                        invoice_doc.write_off_cost_center = write_off_cost_center
                        invoice_doc.write_off_amount = write_off_amount
                        invoice_doc.base_write_off_amount = write_off_amount  # Assuming same currency
                except Exception as e:
                    frappe.log_error(
                        f"Failed to apply write-off from POS Profile {pos_profile}: {e}",
                        "POS Write-Off Error"
                    )

        # Check if POS Settings allows negative stock
        pos_settings_allow_negative = False
        if pos_profile:
            pos_settings_allow_negative = cint(
                frappe.db.get_value(
                    "POS Settings",
                    {"pos_profile": pos_profile},
                    "allow_negative_stock"
                ) or 0
            )

        # Validate stock availability only if negative stock is not allowed
        if not pos_settings_allow_negative:
            _validate_stock_on_invoice(invoice_doc)

        # Save before submit
        invoice_doc.flags.ignore_permissions = True
        frappe.flags.ignore_account_permission = True
        invoice_doc.save()

        if giong:
            # A draft moves no stock, so it carries the sale time: the red bar and
            # complete_draft_invoice() compare from it. Completing re-checks
            # whether it can still be booked at that time.
            invoice_doc.db_set(
                {
                    "set_posting_time": 1,
                    "posting_date": ban_luc.date(),
                    "posting_time": ban_luc.strftime("%H:%M:%S"),
                },
                update_modified=False,
            )
            invoice_doc.add_comment(
                "Comment",
                _("Sold while offline and synced later. Held as a draft: invoice {0} with the same items and total was rung up after it. Complete it only if these were two separate sales.").format(
                    ", ".join(g["name"] for g in giong)
                ),
            )
            if sync_record_name:
                # Not _complete_offline_sync(), which swallows errors: a record
                # left Pending would let a resend make a second draft. Failing
                # here rolls the draft back and the till simply retries.
                frappe.db.set_value(
                    "Offline Invoice Sync",
                    sync_record_name,
                    {"sales_invoice": invoice_doc.name, "status": "Synced", "synced_at": now_datetime()},
                )
            giu_nhap = True
            return _ket_qua_giu_nhap(invoice_doc, offline_id, giong)

        # Submit invoice
        invoice_doc.submit()
        invoice_submitted = True

        # Complete the offline sync record
        if sync_record_name:
            _complete_offline_sync(sync_record_name, invoice_doc.name)

        # Handle credit redemption after successful submission
        customer_credit_dict = data.get("customer_credit_dict") or invoice.get("customer_credit_dict")
        redeemed_customer_credit = data.get("redeemed_customer_credit") or invoice.get("redeemed_customer_credit")

        if redeemed_customer_credit and customer_credit_dict:
            try:
                from pos_next.api.credit_sales import redeem_customer_credit
                redeem_customer_credit(invoice_doc.name, customer_credit_dict)
            except Exception as credit_error:
                frappe.log_error(
                    title="Credit Redemption Error",
                    message=f"Invoice: {invoice_doc.name}, Error: {str(credit_error)}\n{frappe.get_traceback()}"
                )
                # Don't fail the entire transaction, just log the error
                frappe.msgprint(
                    _("Invoice submitted successfully but credit redemption failed. Please contact administrator."),
                    alert=True,
                    indicator="orange"
                )

        try:
            from pos_next.api.einvoice_self_service import ensure_self_service_einvoice_token

            ensure_self_service_einvoice_token(invoice_doc.name)
        except Exception:
            frappe.log_error(
                frappe.get_traceback(),
                "POS self-service e-invoice token generation",
            )

        # Return complete invoice details
        result = {
            "name": invoice_doc.name,
            "status": invoice_doc.docstatus,
            "grand_total": invoice_doc.grand_total,
            "total": invoice_doc.total,
            "net_total": invoice_doc.net_total,
            "outstanding_amount": getattr(invoice_doc, "outstanding_amount", 0),
            "paid_amount": getattr(invoice_doc, "paid_amount", 0),
            "change_amount": getattr(invoice_doc, "change_amount", 0),
        }

        # Include offline_id in response for client-side tracking
        if offline_id:
            result["offline_id"] = offline_id

        return result

    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Submit Invoice Error")
        raise

    finally:
        # Cleanup sync record if invoice was not successfully submitted
        if sync_record_name and not invoice_submitted and not giu_nhap:
            _cleanup_failed_sync(sync_record_name)


# ==========================================
# Invoice History Management
# ==========================================


@frappe.whitelist()
def get_invoice(invoice_name):
	"""
	Get a single invoice with all details for POS.

	Args:
		invoice_name: Sales Invoice name

	Returns:
		Complete invoice document with items and payments
	"""
	if not invoice_name:
		frappe.throw(_("Invoice name is required"))

	if not frappe.db.exists("Sales Invoice", invoice_name):
		frappe.throw(_("Invoice {0} does not exist").format(invoice_name))

	# Check permissions
	if not frappe.has_permission("Sales Invoice", "read", invoice_name):
		frappe.throw(_("You don't have permission to view this invoice"))

	# Get invoice document
	invoice = frappe.get_doc("Sales Invoice", invoice_name)

	result = invoice.as_dict()
	# Which bank account the money went to, so the cashier can answer the customer (PM-TASK-00446)
	for row in result.get("payments") or []:
		row["bank_info"] = _payment_bank_info(invoice, "Sales Invoice", invoice.name, row.get("account"), row.get("reference_no"))
	result["payment_entries"] = _invoice_payment_entries(invoice)
	return result


def _payment_bank_info(invoice, voucher_type, voucher_no, account, reference_no=None):
	"""
	Bank name, account number and holder that received this payment, or None.
	Tried in order: the Bank Transaction reconciled with the voucher (what the
	bank actually reported), the till's SePay account for a SePay booking, then
	the company Bank Account on the same ledger account (if it is the only one).
	"""
	from pos_next.api.sepay import _compact, _get_sepay_settings

	if not account:
		return None

	bank_account = None
	for parent in frappe.get_all(
		"Bank Transaction Payments",
		filters={"payment_document": voucher_type, "payment_entry": voucher_no, "docstatus": 1},
		pluck="parent",
	):
		candidate = frappe.db.get_value("Bank Transaction", parent, "bank_account")
		if candidate and frappe.db.get_value("Bank Account", candidate, "account") == account:
			bank_account = candidate
			break
	if not bank_account:
		# Only when one bank sits on this ledger account: with several (all on 112), it would be a guess
		same_ledger = frappe.get_all(
			"Bank Account",
			filters={"account": account, "is_company_account": 1, "disabled": 0},
			pluck="name",
			limit=2,
		)
		if len(same_ledger) == 1:
			bank_account = same_ledger[0]

	settings = _get_sepay_settings(invoice.pos_profile) if invoice.get("pos_profile") else None
	info = None
	if bank_account:
		ba = frappe.db.get_value("Bank Account", bank_account, ["bank", "bank_account_no"], as_dict=True)
		info = {"bank": ba.bank, "account_no": ba.bank_account_no or "", "holder": ""}
	elif settings and str(reference_no or "").startswith("SEPAY-"):
		info = {"bank": settings.sepay_bank_code, "account_no": settings.sepay_bank_account, "holder": ""}

	if info and settings and _compact(info["account_no"]) == _compact(settings.sepay_bank_account):
		info["holder"] = settings.sepay_account_holder or ""
	return info


def _invoice_payment_entries(invoice):
	"""Payment Entries settling this invoice (e.g. SePay manual confirm): they are not in invoice.payments."""
	rows = frappe.db.sql(
		"""
		SELECT pe.name, pe.mode_of_payment, pe.paid_to AS account, pe.reference_no,
			SUM(per.allocated_amount) AS amount
		FROM `tabPayment Entry Reference` per
		JOIN `tabPayment Entry` pe ON pe.name = per.parent
		WHERE per.reference_doctype = 'Sales Invoice' AND per.reference_name = %s AND pe.docstatus = 1
		GROUP BY pe.name
		ORDER BY pe.posting_date, pe.creation
		""",
		(invoice.name,),
		as_dict=True,
	)
	for row in rows:
		row["bank_info"] = _payment_bank_info(invoice, "Payment Entry", row.name, row.account, row.reference_no)
	return rows


# ==========================================
# Paid drafts left behind by a lost connection (PM-TASK-00442)
# ==========================================
#
# A POS sale is two calls: update_invoice saves a draft that already carries the
# payments, then submit_invoice submits it. When the network drops between the
# two, the customer has paid and left with the goods, but the invoice is a
# draft: no stock movement, no revenue - and cleanup_old_drafts used to delete
# it an hour later. Pressing Pay again on the same cart re-sends that draft by
# name (see update_invoice); these two endpoints cover the cart that is gone.


def _la_nhap_da_thu_du(doc):
	return (
		doc.docstatus == 0
		and cint(doc.is_pos)
		and not cint(doc.is_return)
		and flt(doc.grand_total) > 0
		and flt(doc.paid_amount) >= flt(doc.grand_total)
	)


def _nhap_da_thu_cua_quay(invoice_name):
	doc = frappe.get_doc("Sales Invoice", invoice_name)
	if not doc.pos_profile or not frappe.db.exists(
		"POS Profile User", {"parent": doc.pos_profile, "user": frappe.session.user}
	):
		frappe.throw(_("You don't have access to POS Profile {0}").format(doc.pos_profile))
	if not _la_nhap_da_thu_du(doc):
		frappe.throw(_("Only fully paid POS drafts can be handled here"))
	return doc


def _hang_co_tien(rows):
	"""{item_code: qty} of the priced lines. Summed per item because FIFO batch
	splitting changes the row layout; free lines (gift bags) are left out, since
	a till that rings a sale up again often adds or drops one of those."""
	hang = {}
	for r in rows:
		if flt(r.get("amount")):
			hang[r.get("item_code")] = flt(hang.get(r.get("item_code"))) + flt(r.get("qty"))
	return hang


def _hoa_don_giong(doc, tu_luc=None):
	"""Submitted invoices of the same shift that look like the same sale: same
	total, same priced items. The customer is not compared - a sale rung up again
	in a hurry often falls back to another walk-in customer (942611150007 vs
	942611150008, PM-TASK-00451).

	tu_luc: only invoices sold from that moment on, with 1 minute of slack for
	the sync request itself.

	Only a hint for the cashier: two walk-ins buying the same item in a shift
	match too, so this never decides anything on its own.
	"""
	if not doc.get("posa_pos_opening_shift"):
		return []
	# Sale time, not creation: an offline sale synced late is booked at the
	# time it was rung up (_dat_gio_ban_offline)
	ung_vien = frappe.db.sql(
		"""
		SELECT name, posting_time FROM `tabSales Invoice`
		WHERE docstatus = 1 AND is_pos = 1 AND is_return = 0
			AND posa_pos_opening_shift = %(shift)s AND grand_total = %(total)s AND name != %(name)s
			AND (%(tu_luc)s IS NULL OR TIMESTAMP(posting_date, posting_time) >= %(tu_luc)s)
			-- A resale is rung up online. Sales from the offline queue are left
			-- out, or two real sales queued together would hold each other.
			AND NOT EXISTS (
				SELECT 1 FROM `tabOffline Invoice Sync` o WHERE o.sales_invoice = `tabSales Invoice`.name
			)
		""",
		{
			"shift": doc.posa_pos_opening_shift,
			"total": flt(doc.grand_total),
			"name": doc.name or "",
			"tu_luc": add_to_date(tu_luc, minutes=-1) if tu_luc else None,
		},
		as_dict=True,
	)
	if not ung_vien:
		return []
	cua_no = _hang_co_tien(doc.get("items") or [])
	if not cua_no:
		return []
	dong = {}
	for r in frappe.get_all(
		"Sales Invoice Item",
		filters={"parenttype": "Sales Invoice", "parent": ["in", [u.name for u in ung_vien]]},
		fields=["parent", "item_code", "qty", "amount"],
	):
		dong.setdefault(r.parent, []).append(r)
	return [
		{"name": u.name, "posting_time": str(u.posting_time or "")[:5]}
		for u in ung_vien
		if _hang_co_tien(dong.get(u.name, [])) == cua_no
	]


def _gio_ban(doc):
	return get_datetime(f"{doc.posting_date} {doc.posting_time}") if doc.get("posting_date") else None


def _dat_gio_ban_offline(doc, offline_sold_ago_ms, offline_sold_at=None):
	"""Book an offline sale at the time the till rang it up, not at sync time
	(PM-TASK-00451: 942611150008 was sold around 13:00 and booked at 14:05).

	The till sends how long ago the sale was (offline_sold_ago_ms), measured on
	its own clock, so a till clock that is wrong or in another time zone does
	not matter. offline_sold_at (the till's local time) is the fallback.

	The sale is booked back only while that is today, inside the still-open
	shift, and no stock of its items has moved in that warehouse since: booking
	behind a later movement can make batch/stock validation fail at that time
	and forces a valuation repost. Otherwise it keeps the sync time and Remarks
	say when it was sold.
	Returns the sale time (applied or not, None if unknown): a resale can only
	come after it either way.
	"""
	bay_gio = now_datetime()
	ban_luc = None
	if cint(offline_sold_ago_ms) > 0:
		ban_luc = add_to_date(bay_gio, seconds=-(cint(offline_sold_ago_ms) // 1000))
	elif offline_sold_at:
		try:
			ban_luc = min(get_datetime(offline_sold_at), bay_gio)
		except Exception:
			ban_luc = None
	if not ban_luc:
		return None

	shift = doc.get("posa_pos_opening_shift")
	ca = (
		frappe.db.get_value("POS Opening Shift", shift, ["status", "period_start_date"], as_dict=True)
		if shift
		else None
	)
	hop_le = (
		ca
		and ca.status == "Open"
		and ban_luc.date() == bay_gio.date()
		and get_datetime(ca.period_start_date) <= ban_luc
		and not _kho_da_phat_sinh_sau(doc, ban_luc)
	)
	if not hop_le:
		ghi_chu = _("Sold offline at {0}, synced at {1}.").format(
			ban_luc.strftime("%d-%m-%Y %H:%M"), bay_gio.strftime("%d-%m-%Y %H:%M")
		)
		doc.remarks = (doc.get("remarks") + "\n" if doc.get("remarks") else "") + ghi_chu
		return ban_luc
	doc.set_posting_time = 1
	doc.posting_date = ban_luc.date()
	doc.posting_time = ban_luc.strftime("%H:%M:%S")
	return ban_luc


def _kho_da_phat_sinh_sau(doc, ban_luc):
	"""Has any item of the invoice moved in its warehouse after ban_luc?"""
	kho_mac_dinh = doc.get("set_warehouse") or (
		frappe.get_cached_value("POS Profile", doc.pos_profile, "warehouse") if doc.get("pos_profile") else None
	)
	cap = {(d.item_code, d.get("warehouse") or kho_mac_dinh) for d in doc.get("items") or [] if d.item_code}
	cap = {c for c in cap if c[1]}
	if not cap:
		return False
	return bool(
		frappe.db.sql(
			"""
			SELECT 1 FROM `tabStock Ledger Entry`
			WHERE is_cancelled = 0 AND (item_code, warehouse) IN %(cap)s
				AND TIMESTAMP(posting_date, posting_time) > %(ban_luc)s
			LIMIT 1
			""",
			{"cap": tuple(cap), "ban_luc": ban_luc},
		)
	)


def _ket_qua_giu_nhap(doc, offline_id, giong=None):
	if giong is None:
		giong = _hoa_don_giong(doc, tu_luc=_gio_ban(doc))
	return {
		"name": doc.name,
		"status": doc.docstatus,
		"grand_total": doc.grand_total,
		"held_as_draft": True,
		"similar": giong,
		"offline_id": offline_id,
	}


@frappe.whitelist()
def complete_draft_invoice(invoice_name, confirm_similar=0):
	"""Submit a paid POS draft from Invoice Details (PM-TASK-00442)."""
	doc = _nhap_da_thu_cua_quay(invoice_name)

	shift = doc.get("posa_pos_opening_shift")
	if not shift or frappe.db.get_value("POS Opening Shift", shift, "status") != "Open":
		frappe.throw(
			_("Shift {0} is closed. Ask accounting to record invoice {1} for its original date.").format(
				shift or "-", doc.name
			)
		)

	if not cint(confirm_similar):
		giong = _hoa_don_giong(doc, tu_luc=_gio_ban(doc))
		if giong:
			return {"needs_confirm": True, "similar": giong}

	# A draft held from the offline queue (PM-TASK-00451) still carries its sale
	# time. Stock moved since then: book it now instead (see _dat_gio_ban_offline).
	gio_ban = _gio_ban(doc)
	if cint(doc.set_posting_time) and gio_ban and _kho_da_phat_sinh_sau(doc, gio_ban):
		bay_gio = now_datetime()
		doc.posting_date = bay_gio.date()
		doc.posting_time = bay_gio.strftime("%H:%M:%S")
		ghi_chu = _("Sold offline at {0}, synced at {1}.").format(
			gio_ban.strftime("%d-%m-%Y %H:%M"), bay_gio.strftime("%d-%m-%Y %H:%M")
		)
		if ghi_chu not in (doc.remarks or ""):
			doc.remarks = (doc.remarks + "\n" if doc.remarks else "") + ghi_chu
		doc.flags.ignore_permissions = True
		doc.save()
	# The coupon is not counted again here: step 2 may have counted it already
	return submit_invoice(
		invoice={"name": doc.name, "doctype": "Sales Invoice", "pos_profile": doc.pos_profile},
		data={},
	)


@frappe.whitelist()
def delete_paid_draft(invoice_name):
	"""Drop a paid POS draft whose sale did not happen (PM-TASK-00442)."""
	doc = _nhap_da_thu_cua_quay(invoice_name)
	frappe.delete_doc("Sales Invoice", doc.name, force=True, ignore_permissions=True)
	return doc.name


@frappe.whitelist()
def get_paid_drafts(pos_profile):
	"""Paid POS drafts of this till waiting for a cashier (PM-TASK-00442/00451):
	left by a dropped connection, or an offline sale held as a likely resale.
	The POS lists them above the cart so they are not forgotten."""
	if not frappe.db.exists("POS Profile User", {"parent": pos_profile, "user": frappe.session.user}):
		frappe.throw(_("You don't have access to POS Profile {0}").format(pos_profile))
	nhap = frappe.db.sql(
		"""
		SELECT si.name, si.customer, si.customer_name, si.grand_total, si.posting_date, si.posting_time
		FROM `tabSales Invoice` si
		LEFT JOIN `tabPOS Opening Shift` ca ON ca.name = si.posa_pos_opening_shift
		WHERE si.docstatus = 0 AND si.is_pos = 1 AND si.is_return = 0 AND si.pos_profile = %(pos_profile)s
			AND si.grand_total > 0 AND si.paid_amount >= si.grand_total
		-- Open shift first: those are the ones the cashier can still complete
		ORDER BY (ca.status = 'Open') DESC, si.creation DESC
		LIMIT 20
		""",
		{"pos_profile": pos_profile},
		as_dict=True,
	)
	if not nhap:
		return []
	offline = set(
		frappe.get_all(
			"Offline Invoice Sync",
			filters={"sales_invoice": ["in", [n.name for n in nhap]]},
			pluck="sales_invoice",
		)
	)
	for n in nhap:
		n.from_offline = n.name in offline
		n.similar = [g["name"] for g in _hoa_don_giong(frappe.get_doc("Sales Invoice", n.name), tu_luc=_gio_ban(n))]
		n.posting_time = str(n.posting_time or "")[:5]
	return nhap


@frappe.whitelist()
def get_print_receipt_data(invoice_name, include_sepay_qr=True):
	"""
	Receipt for thermal print, optional SePay VietQR for bank transfer.
	"""
	data = get_invoice(invoice_name)
	from pos_next.api.receipt_print import (
		enrich_invoice_dict_for_print,
		ha_vang_receipt_meta_for_jinja,
	)

	data.update(enrich_invoice_dict_for_print(data))

	# Bổ sung đúng bộ trường mà mẫu in "HÓA ĐƠN BÁN LẺ" dùng, để phiếu in thẳng
	# xuống máy in nhiệt lấy chung một nguồn số liệu với mẫu in của hệ thống.
	# Thiếu bộ này thì bản in USB tự bịa lấy nhãn và tổng tiền riêng — đó là gốc
	# của chuyện một cửa hàng in ra hai mẫu khác nhau (PM-TASK-00116).
	try:
		data.update(ha_vang_receipt_meta_for_jinja(frappe.get_doc("Sales Invoice", invoice_name)))
	except Exception:
		frappe.log_error(frappe.get_traceback(), "get_print_receipt_data: ha_vang_receipt_meta")

	try:
		from pos_next.api.einvoice_self_service import get_self_service_qr_payload

		es = get_self_service_qr_payload(invoice_name)
		if es:
			data["einvoice_self_service_qr"] = es
	except Exception:
		pass

	if not cint(include_sepay_qr) or not data.get("pos_profile"):
		return data

	outstanding = flt(data.get("outstanding_amount"))
	if outstanding <= 0:
		return data

	amount = outstanding

	try:
		from pos_next.api.sepay import get_vietqr_url
		qr = get_vietqr_url(
			pos_profile=data["pos_profile"],
			amount=amount,
			invoice_id=data["name"],
			template="compact",
		)
		if qr and qr.get("enabled") and qr.get("qr_url"):
			data["sepay_qr"] = qr
	except Exception:
		pass
	return data

@frappe.whitelist()
def mark_invoice_printed(invoice_name):
	"""Đánh dấu hóa đơn đã in — lần in sau hiển thị IN LẠI trên phiếu."""
	if not invoice_name or not frappe.db.exists("Sales Invoice", invoice_name):
		frappe.throw(_("Sales Invoice {0} not found").format(invoice_name))
	if not frappe.get_meta("Sales Invoice").has_field("posa_is_printed"):
		return {"ok": True, "skipped": True}
	if cint(frappe.db.get_value("Sales Invoice", invoice_name, "posa_is_printed")):
		return {"ok": True, "already_printed": True}
	frappe.db.set_value(
		"Sales Invoice",
		invoice_name,
		"posa_is_printed",
		1,
		update_modified=False,
	)
	frappe.db.commit()
	return {"ok": True}


@frappe.whitelist()
def get_invoices(pos_profile, limit=100):
	"""
	Get list of invoices for a POS Profile.

	Args:
		pos_profile: POS Profile name
		limit: Maximum number of invoices to return (default 100)

	Returns:
		List of invoices with details
	"""
	if not pos_profile:
		frappe.throw(_("POS Profile is required"))

	# Check if user has access to this POS Profile
	has_access = frappe.db.exists(
		"POS Profile User",
		{"parent": pos_profile, "user": frappe.session.user}
	)

	if not has_access and not frappe.has_permission("Sales Invoice", "read"):
		frappe.throw(_("You don't have access to this POS Profile"))

	# Trạng thái HĐĐT (PM-TASK-00570): chỉ có khi site cài mbwnext_einvoice (ô created_einvoice)
	einvoice_cols = ""
	if frappe.db.has_column("Sales Invoice", "created_einvoice"):
		einvoice_cols = ", created_einvoice"
		for col in ("einvoice_no", "einvoice_cqt_status"):
			if frappe.db.has_column("Sales Invoice", col):
				einvoice_cols += ", " + col

	# Query for invoices
	invoices = frappe.db.sql("""
		SELECT
			name,
			customer,
			customer_name,
			posting_date,
			posting_time,
			grand_total,
			paid_amount,
			outstanding_amount,
			status,
			docstatus,
			is_return,
			return_against
			{einvoice_cols}
		FROM
			`tabSales Invoice`
		WHERE
			pos_profile = %(pos_profile)s
			AND docstatus = 1
			AND is_pos = 1
		ORDER BY
			posting_date DESC,
			posting_time DESC
		LIMIT %(limit)s
	""".replace("{einvoice_cols}", einvoice_cols), {
		"pos_profile": pos_profile,
		"limit": limit
	}, as_dict=True)

	# Load items for each invoice for filtering purposes
	for invoice in invoices:
		items = frappe.db.sql("""
			SELECT
				item_code,
				item_name,
				qty,
				rate,
				amount
			FROM
				`tabSales Invoice Item`
			WHERE
				parent = %(invoice_name)s
			ORDER BY
				idx
		""", {
			"invoice_name": invoice.name
		}, as_dict=True)
		invoice.items = items

	return invoices


# ==========================================
# Draft Invoice Management
# ==========================================


@frappe.whitelist()
def get_draft_invoices(pos_opening_shift, doctype="Sales Invoice"):
    """Get all draft invoices for a POS opening shift."""
    filters = {
        "docstatus": 0,
    }

    # Add pos_opening_shift filter if the field exists
    if frappe.db.has_column(doctype, "pos_opening_shift"):
        filters["pos_opening_shift"] = pos_opening_shift

    # Performance: Get all invoice names first
    invoices_list = frappe.get_list(
        doctype,
        filters=filters,
        fields=["name"],
        limit_page_length=0,
        order_by="modified desc",
    )

    # Performance: Batch load all documents at once using get_cached_doc
    # This leverages Frappe's internal caching and is faster than individual queries
    data = []
    for invoice in invoices_list:
        data.append(frappe.get_cached_doc(doctype, invoice["name"]))

    return data


@frappe.whitelist()
def delete_invoice(invoice):
    """Delete draft invoice."""
    doctype = "Sales Invoice"

    if not frappe.db.exists(doctype, invoice):
        frappe.throw(_("Invoice {0} does not exist").format(invoice))

    # Check if it's a draft
    if frappe.db.get_value(doctype, invoice, "docstatus") != 0:
        frappe.throw(_("Cannot delete submitted invoice {0}").format(invoice))

    frappe.delete_doc(doctype, invoice, force=1)
    return _("Invoice {0} Deleted").format(invoice)


@frappe.whitelist()
def cleanup_old_drafts(pos_profile=None, max_age_hours=24):
    """
    Clean up old draft POS invoices to prevent stock reservation issues.
    Deletes drafts older than max_age_hours (default 24 hours).

    Scope is deliberately narrow - see the two guards below. The delete itself
    runs with ignore_permissions because cashiers hold no delete permission on
    Sales Invoice, so anything this function is allowed to see, it WILL delete.
    """
    from datetime import datetime, timedelta

    doctype = "Sales Invoice"

    # pos_profile is mandatory. Without it the filters below match EVERY draft
    # Sales Invoice in the system - manually entered and Data Import ones
    # included - and the elevated delete happily wipes them (PM-TASK-00109: 43
    # imported drafts of another user destroyed in one logout). A missing value
    # is normal rather than exceptional: clearCart() also runs on the login
    # screen, where posProfile is still null.
    if not pos_profile:
        return {"deleted": 0, "message": "POS Profile is required"}

    # The caller must actually operate this till, otherwise any logged-in user
    # could clear another store's drafts just by passing its profile name.
    # Same access rule as get_pos_profile_data() in pos_next/api/pos_profile.py.
    if not frappe.db.exists(
        "POS Profile User", {"parent": pos_profile, "user": frappe.session.user}
    ):
        frappe.throw(_("You don't have access to POS Profile {0}").format(pos_profile))

    cutoff_time = datetime.now() - timedelta(hours=int(max_age_hours))

    # A till taking SePay transfers leaves the QR draft unpaid until the bank
    # money arrives. Customers do transfer late; delete the draft after an hour
    # and the webhook finds no invoice for money already in the bank. Keep such
    # drafts for a day on SePay tills.
    from pos_next.api.sepay import SEPAY_DRAFT_KEEP_HOURS, _get_sepay_settings

    if _get_sepay_settings(pos_profile):
        cutoff_time = min(cutoff_time, datetime.now() - timedelta(hours=SEPAY_DRAFT_KEEP_HOURS))

    # Drafts kept on purpose (paid in full, see below) are left out in SQL, not
    # skipped in the loop: otherwise they fill the 100-row batch and the drafts
    # behind them are never reached.
    old_drafts = frappe.db.sql(
        """
        SELECT name, modified, grand_total, paid_amount
        FROM `tabSales Invoice`
        WHERE docstatus = 0
            -- is_pos is set unconditionally on every invoice this app creates (see
            -- update_invoice()), so POS drafts are never missed - but invoices typed
            -- into the desk are, and they are none of this function's business.
            AND is_pos = 1
            AND pos_profile = %(pos_profile)s
            AND modified < %(cutoff)s
            AND NOT (grand_total > 0 AND paid_amount >= grand_total)
        ORDER BY modified
        LIMIT 100
        """,
        {"pos_profile": pos_profile, "cutoff": cutoff_time.strftime("%Y-%m-%d %H:%M:%S")},
        as_dict=True,
    )

    deleted_count = 0
    for draft in old_drafts:
        # Paid in full = step 1 (update_invoice) saved the draft with the
        # customer's money on it, but step 2 (submit_invoice) never landed -
        # typically the network dropped in between. The goods have left the
        # shop: deleting it erases the sale (PM-TASK-00442: Payoo 2.906.400 of
        # 362611120003 wiped an hour later by the next sale's clearCart). Keep
        # it so the till can finish it from Invoice Details.
        if flt(draft.get("grand_total")) > 0 and flt(draft.get("paid_amount")) >= flt(
            draft.get("grand_total")
        ):
            continue
        try:
            frappe.delete_doc(
                doctype, draft["name"], force=True, ignore_permissions=True
            )
            deleted_count += 1
        except Exception as e:
            frappe.log_error(
                f"Failed to delete draft {draft['name']}: {str(e)}",
                "Draft Cleanup Error",
            )

    return {
        "deleted": deleted_count,
        "message": f"Cleaned up {deleted_count} old draft invoices",
    }


# ==========================================
# Return Invoice Management
# ==========================================


@frappe.whitelist()
def get_returnable_invoices(limit=50, pos_profile=None):
    """Get list of invoices that have items available for return.
    Filters by return validity period if configured in POS Settings.

    Uses query builder with LEFT JOINs to calculate original and returned quantities
    in a single query. Returns invoices where total_original_qty > total_returned_qty.
    """
    from frappe.query_builder.functions import Sum, Coalesce, Abs
    from frappe.query_builder import Case
    from frappe.utils import add_days, today

    # Check return validity days from POS Settings
    return_validity_days = 0
    if pos_profile:
        return_validity_days = cint(
            frappe.db.get_value(
                "POS Settings",
                {"pos_profile": pos_profile},
                "return_validity_days"
            ) or 0
        )

    # Define tables
    si = frappe.qb.DocType("Sales Invoice")
    si_item = frappe.qb.DocType("Sales Invoice Item")
    ret_si = frappe.qb.DocType("Sales Invoice").as_("ret_si")
    ret_item = frappe.qb.DocType("Sales Invoice Item").as_("ret_item")

    # Build query with query builder
    query = (
        frappe.qb.from_(si)
        .left_join(si_item).on(si_item.parent == si.name)
        .left_join(ret_si).on(
            (ret_si.return_against == si.name)
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .left_join(ret_item).on(
            (ret_item.parent == ret_si.name)
            & ((ret_item.sales_invoice_item == si_item.name) | (ret_item.item_code == si_item.item_code))
        )
        .select(
            si.name,
            si.customer,
            si.customer_name,
            si.contact_mobile,
            si.posting_date,
            si.grand_total,
            si.status,
            Coalesce(Sum(Case().when(ret_item.qty.isnotnull(), Abs(ret_item.qty)).else_(0)), 0).as_("total_returned_qty"),
            Coalesce(Sum(Case().when(si_item.qty.isnotnull(), si_item.qty).else_(0)), 0).as_("total_original_qty"),
        )
        .where(
            (si.docstatus == 1)
            & (si.is_return == 0)
            & (si.is_pos == 1)
        )
        .groupby(si.name)
        .orderby(si.posting_date, order=frappe.qb.desc)
        .orderby(si.creation, order=frappe.qb.desc)
        .limit(cint(limit))
    )

    # Only show invoices from the current POS Profile
    if pos_profile:
        query = query.where(si.pos_profile == pos_profile)

    # Add date filter if return validity is configured
    if return_validity_days > 0:
        cutoff_date = add_days(today(), -return_validity_days)
        query = query.where(si.posting_date >= cutoff_date)

    # Execute and filter results with HAVING equivalent (post-filter)
    results = query.run(as_dict=True)

    # Filter: only include invoices where original qty > returned qty
    returnable_invoices = [
        inv for inv in results
        if flt(inv.get("total_original_qty", 0)) > flt(inv.get("total_returned_qty", 0))
    ]

    return returnable_invoices


@frappe.whitelist()
def search_invoice_by_number(search_term, pos_profile=None):
    """Search for invoices by invoice number for the current POS Profile.
    No date restrictions - searches returnable invoices matching the term.

    Uses query builder with LEFT JOINs to calculate remaining returnable quantities.
    Only returns invoices that have items available for return.

    Args:
        search_term: Invoice number or partial number to search for (min 3 chars)
        pos_profile: Current POS Profile — only invoices from this profile are returned

    Returns:
        List of matching invoices with return availability info (max 10 results)
    """
    from frappe.query_builder.functions import Sum, Coalesce, Abs
    from frappe.query_builder import Case

    if not search_term or len(search_term) < 3:
        return []

    search_term = cstr(search_term).strip()

    # Define tables
    si = frappe.qb.DocType("Sales Invoice")
    si_item = frappe.qb.DocType("Sales Invoice Item")
    ret_si = frappe.qb.DocType("Sales Invoice").as_("ret_si")
    ret_item = frappe.qb.DocType("Sales Invoice Item").as_("ret_item")

    # Build query with query builder
    conditions = (
        (si.docstatus == 1)
        & (si.is_return == 0)
        & (si.is_pos == 1)
        & (si.name.like(f"%{search_term}%"))
    )
    if pos_profile:
        conditions = conditions & (si.pos_profile == pos_profile)

    query = (
        frappe.qb.from_(si)
        .left_join(si_item).on(si_item.parent == si.name)
        .left_join(ret_si).on(
            (ret_si.return_against == si.name)
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .left_join(ret_item).on(
            (ret_item.parent == ret_si.name)
            & ((ret_item.sales_invoice_item == si_item.name) | (ret_item.item_code == si_item.item_code))
        )
        .select(
            si.name,
            si.customer,
            si.customer_name,
            si.contact_mobile,
            si.posting_date,
            si.grand_total,
            si.status,
            Coalesce(Sum(Case().when(ret_item.qty.isnotnull(), Abs(ret_item.qty)).else_(0)), 0).as_("total_returned_qty"),
            Coalesce(Sum(Case().when(si_item.qty.isnotnull(), si_item.qty).else_(0)), 0).as_("total_original_qty"),
        )
        .where(conditions)
        .groupby(si.name)
        .orderby(si.posting_date, order=frappe.qb.desc)
        .orderby(si.creation, order=frappe.qb.desc)
        .limit(10)
    )

    results = query.run(as_dict=True)

    # Filter: only include invoices where original qty > returned qty
    matching_invoices = [
        inv for inv in results
        if flt(inv.get("total_original_qty", 0)) > flt(inv.get("total_returned_qty", 0))
    ]

    return matching_invoices


@frappe.whitelist()
def check_invoice_return_validity(invoice_name, pos_profile=None):
    """Check if an invoice is within the return validity period and same POS Profile.

    Returns detailed information for the UI to display, including:
    - valid: Boolean indicating if return is allowed
    - error_type: 'not_found', 'wrong_pos_profile', or 'return_period_expired' if invalid
    - Additional context (invoice_date, days_since, allowed_days) for expired returns
    """
    from frappe.utils import date_diff, getdate, formatdate

    # Fetch only the fields needed for validation
    si = frappe.qb.DocType("Sales Invoice")
    invoice_data = (
        frappe.qb.from_(si)
        .select(si.pos_profile, si.posting_date)
        .where(si.name == invoice_name)
    ).run(as_dict=True)

    if not invoice_data:
        return {
            "valid": False,
            "error_type": "not_found",
            "message": _("Invoice {0} does not exist").format(invoice_name)
        }

    invoice_info = invoice_data[0]

    if pos_profile and invoice_info.pos_profile and invoice_info.pos_profile != pos_profile:
        return {
            "valid": False,
            "error_type": "wrong_pos_profile",
            "message": _(
                "Invoice {0} belongs to POS Profile {1}. Returns can only be processed from the same POS."
            ).format(invoice_name, invoice_info.pos_profile),
        }

    # Check return validity period from POS Settings
    if invoice_info.pos_profile:
        return_validity_days = cint(
            frappe.db.get_value(
                "POS Settings",
                {"pos_profile": invoice_info.pos_profile},
                "return_validity_days"
            ) or 0
        )

        if return_validity_days > 0:
            days_since_invoice = date_diff(getdate(nowdate()), getdate(invoice_info.posting_date))
            if days_since_invoice > return_validity_days:
                return {
                    "valid": False,
                    "error_type": "return_period_expired",
                    "invoice_name": invoice_name,
                    "invoice_date": formatdate(invoice_info.posting_date),
                    "days_since": days_since_invoice,
                    "allowed_days": return_validity_days,
                    "message": _("Return period has expired")
                }

    return {"valid": True}


@frappe.whitelist()
def get_invoice_for_return(invoice_name):
    """Get invoice with return tracking - calculates remaining qty for each item.
    Also validates return validity period based on POS Settings.

    Returns the full invoice document with each item's qty adjusted to show
    only the remaining returnable quantity (original qty minus already returned).
    """
    from frappe.utils import date_diff, getdate
    from frappe.query_builder.functions import Sum, Abs, Coalesce

    # Validate invoice exists and get fields needed for return period check
    si = frappe.qb.DocType("Sales Invoice")
    invoice_check = (
        frappe.qb.from_(si)
        .select(si.pos_profile, si.posting_date)
        .where(si.name == invoice_name)
    ).run(as_dict=True)

    if not invoice_check:
        frappe.throw(_("Invoice {0} does not exist").format(invoice_name))

    invoice_info = invoice_check[0]

    # Check return validity period from POS Settings
    if invoice_info.pos_profile:
        return_validity_days = cint(
            frappe.db.get_value(
                "POS Settings",
                {"pos_profile": invoice_info.pos_profile},
                "return_validity_days"
            ) or 0
        )

        if return_validity_days > 0:
            days_since_invoice = date_diff(getdate(nowdate()), getdate(invoice_info.posting_date))
            if days_since_invoice > return_validity_days:
                frappe.throw(
                    _("Return period has expired. Invoice {0} was created {1} days ago. "
                      "Returns are only allowed within {2} days of purchase.").format(
                        invoice_name, days_since_invoice, return_validity_days
                    )
                )

    # Aggregate quantities already returned from previous return invoices.
    # Uses COALESCE to match by sales_invoice_item (row ID) first, then item_code as fallback.
    ret_si = frappe.qb.DocType("Sales Invoice")
    ret_item = frappe.qb.DocType("Sales Invoice Item")

    returned_qty_results = (
        frappe.qb.from_(ret_si)
        .inner_join(ret_item).on(ret_item.parent == ret_si.name)
        .select(
            Coalesce(ret_item.sales_invoice_item, ret_item.item_code).as_("key_field"),
            Sum(Abs(ret_item.qty)).as_("returned_qty")
        )
        .where(
            (ret_si.return_against == invoice_name)
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .groupby(Coalesce(ret_item.sales_invoice_item, ret_item.item_code))
    ).run(as_dict=True)

    returned_qty = {row["key_field"]: flt(row["returned_qty"]) for row in returned_qty_results}

    # Get the full invoice document (needed for complete response)
    invoice = frappe.get_doc("Sales Invoice", invoice_name)
    invoice_dict = invoice.as_dict()

    # Calculate remaining quantities
    updated_items = []
    for item in invoice_dict.get("items", []):
        # Check how much has been returned using the item's name (row ID)
        already_returned = returned_qty.get(item.name, 0)
        remaining_qty = flt(item.qty) - already_returned

        if remaining_qty > 0:
            item_copy = item.copy()
            item_copy["original_qty"] = item.qty
            item_copy["qty"] = remaining_qty
            item_copy["already_returned"] = already_returned
            updated_items.append(item_copy)

    invoice_dict["items"] = updated_items
    return invoice_dict


def _parse_item_wise_tax_detail(raw_detail):
    """Parse item_wise_tax_detail from string or dict format."""
    if not raw_detail:
        return {}
    if isinstance(raw_detail, str):
        return json.loads(raw_detail)
    return raw_detail


def _build_item_tax_map(taxes: list) -> dict:
    """Build item_code -> tax_amount map from taxes child table.

    Args:
        taxes: List of tax row dicts containing item_wise_tax_detail

    Returns:
        Dict mapping item_code to total tax amount (absolute value)

    Note:
        item_wise_tax_detail format: {"ITEM-CODE": [tax_rate, tax_amount]}
        Return documents have negative amounts, hence abs() is used.
    """
    from collections import defaultdict
    tax_map = defaultdict(float)

    for tax_row in taxes:
        try:
            details = _parse_item_wise_tax_detail(tax_row.get("item_wise_tax_detail"))
            for item_code, (_, tax_amount) in details.items():
                tax_map[item_code] += abs(flt(tax_amount))
        except (json.JSONDecodeError, TypeError, ValueError, KeyError):
            continue

    return dict(tax_map)


def _check_free_item_return_requirement(original_invoice_name, return_items, doctype="Sales Invoice"):
    """Check that free items are included when their paired paid items are returned (Option A).

    Returns {"valid": False, "message": "..."} if validation fails, else None.
    """
    from frappe.query_builder.functions import Sum, Abs, Coalesce

    si_item = frappe.qb.DocType(f"{doctype} Item")
    orig_items = (
        frappe.qb.from_(si_item)
        .select(si_item.name, si_item.item_code, si_item.qty, si_item.pricing_rules, si_item.is_free_item)
        .where(si_item.parent == original_invoice_name)
    ).run(as_dict=True)

    all_rule_names = set()
    for item in orig_items:
        all_rule_names.update(_parse_pricing_rule_names(item.get("pricing_rules")))

    if not all_rule_names:
        return None

    product_rule_names = set(frappe.get_all(
        "Pricing Rule",
        filters={"name": ["in", list(all_rule_names)], "price_or_product_discount": "Product"},
        pluck="name",
    ))

    if not product_rule_names:
        return None

    # Previously returned quantities (to detect free items already returned)
    ret_si = frappe.qb.DocType(doctype)
    ret_item_q = frappe.qb.DocType(f"{doctype} Item")
    returned_rows = (
        frappe.qb.from_(ret_si)
        .inner_join(ret_item_q).on(ret_item_q.parent == ret_si.name)
        .select(
            Coalesce(ret_item_q.sales_invoice_item, ret_item_q.item_code).as_("key_field"),
            Sum(Abs(ret_item_q.qty)).as_("returned_qty"),
        )
        .where(
            (ret_si.return_against == original_invoice_name)
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .groupby(Coalesce(ret_item_q.sales_invoice_item, ret_item_q.item_code))
    ).run(as_dict=True)
    returned_qty_map = {r["key_field"]: flt(r["returned_qty"]) for r in returned_rows}

    # Build rule → free items map (only items still returnable)
    free_by_rule = {}
    for item in orig_items:
        if not item.get("is_free_item"):
            continue
        rules = [r for r in _parse_pricing_rule_names(item.get("pricing_rules")) if r in product_rule_names]
        remaining = flt(item.qty) - flt(returned_qty_map.get(item.name, 0))
        if remaining <= 0:
            continue
        for rule in rules:
            free_by_rule.setdefault(rule, []).append({
                "row_id": item.name,
                "item_code": item.item_code,
            })

    if not free_by_rule:
        return None

    returning_row_ids = {
        item.get("sales_invoice_item")
        for item in return_items
        if item.get("sales_invoice_item")
    }
    orig_by_row_id = {item.name: item for item in orig_items}

    for ret_item_data in return_items:
        row_id = ret_item_data.get("sales_invoice_item")
        if not row_id:
            continue
        orig = orig_by_row_id.get(row_id)
        if not orig or orig.get("is_free_item"):
            continue

        paid_rules = [r for r in _parse_pricing_rule_names(orig.get("pricing_rules")) if r in product_rule_names]
        for rule in paid_rules:
            for free_entry in free_by_rule.get(rule, []):
                if free_entry["row_id"] not in returning_row_ids:
                    return {
                        "valid": False,
                        "message": _(
                            "Mặt hàng {0} được bán kèm hàng tặng ({1}). "
                            "Vui lòng chọn trả kèm hàng tặng."
                        ).format(orig.item_code, free_entry["item_code"]),
                    }

    return None


def _compute_free_item_linkage(items, invoice_name):
    """Annotate return items with free item pairing for frontend enforcement (Option A).

    Reads pricing_rules from the ORIGINAL invoice (not the return doc) because
    make_sales_return may clear pricing_rules on copied items.

    Adds to paid items:  free_item_row_ids = [original Sales Invoice Item names of free items]
    Adds to free items:  paired_paid_item_row_id = original Sales Invoice Item name of paid item
    """
    # Quick exit if no free items present
    if not any(item.get("is_free_item") for item in items):
        return

    # Read original invoice items' pricing_rules directly from DB (reliable source)
    si_item = frappe.qb.DocType("Sales Invoice Item")
    orig_items = (
        frappe.qb.from_(si_item)
        .select(si_item.name, si_item.item_code, si_item.pricing_rules, si_item.is_free_item)
        .where(si_item.parent == invoice_name)
    ).run(as_dict=True)

    all_rule_names = set()
    for oi in orig_items:
        all_rule_names.update(_parse_pricing_rule_names(oi.get("pricing_rules")))

    if not all_rule_names:
        return

    product_rule_names = set(frappe.get_all(
        "Pricing Rule",
        filters={"name": ["in", list(all_rule_names)], "price_or_product_discount": "Product"},
        pluck="name",
    ))

    if not product_rule_names:
        return

    # Build rule → original item name maps
    paid_by_rule = {}
    free_by_rule = {}
    for oi in orig_items:
        rules = [r for r in _parse_pricing_rule_names(oi.get("pricing_rules")) if r in product_rule_names]
        if not rules:
            continue
        bucket = free_by_rule if oi.get("is_free_item") else paid_by_rule
        for rule in rules:
            bucket.setdefault(rule, []).append(oi.name)

    orig_by_name = {oi.name: oi for oi in orig_items}

    # Annotate return doc items via sales_invoice_item → original item linkage
    for item in items:
        orig_row_id = item.get("sales_invoice_item")
        if not orig_row_id:
            continue
        orig = orig_by_name.get(orig_row_id)
        if not orig:
            continue

        rules = [r for r in _parse_pricing_rule_names(orig.get("pricing_rules")) if r in product_rule_names]
        if not rules:
            continue

        if orig.get("is_free_item"):
            for rule in rules:
                paid_list = paid_by_rule.get(rule, [])
                if paid_list:
                    item["paired_paid_item_row_id"] = paid_list[0]
                    break
        else:
            linked = []
            for rule in rules:
                for free_orig_id in free_by_rule.get(rule, []):
                    if free_orig_id not in linked:
                        linked.append(free_orig_id)
            if linked:
                item["free_item_row_ids"] = linked


def _build_return_transaction_rule_data(invoice_name, invoice_info, has_tpr_field):
    """Build KM reclaim metadata for bill-level (Transaction) pricing rules on return."""
    from frappe.utils import cstr

    header_discount = flt(invoice_info.get("discount_amount") or 0)
    add_disc_pct = flt(invoice_info.get("additional_discount_percentage") or 0)

    if header_discount <= 0 and add_disc_pct <= 0:
        return None

    tpr_name = None
    if has_tpr_field:
        tpr_name = cstr(invoice_info.get("posa_transaction_pricing_rule") or "").strip() or None

    company = invoice_info.get("company") or frappe.db.get_value(
        "Sales Invoice", invoice_name, "company"
    )

    if not tpr_name and company:
        candidates = frappe.get_all(
            "Pricing Rule",
            filters={
                "apply_on": "Transaction",
                "disable": 0,
                "selling": 1,
                "company": company,
                "price_or_product_discount": "Price",
            },
            fields=["name", "discount_percentage", "discount_amount"],
            order_by="priority desc, name asc",
        )
        for row in candidates:
            if (
                header_discount > 0
                and row.discount_amount
                and abs(flt(row.discount_amount) - header_discount) < 0.01
            ):
                tpr_name = row.name
                break
            if (
                add_disc_pct > 0
                and row.discount_percentage
                and abs(flt(row.discount_percentage) - add_disc_pct) < 0.01
            ):
                tpr_name = row.name
                break

        if not tpr_name:
            for row in candidates:
                try:
                    rule_doc = frappe.get_cached_doc("Pricing Rule", row.name)
                    pct, amt = _get_rule_discount_values(rule_doc)
                except Exception:
                    continue
                if header_discount > 0 and amt and abs(flt(amt) - header_discount) < 0.01:
                    tpr_name = row.name
                    break
                if add_disc_pct > 0 and pct and abs(flt(pct) - add_disc_pct) < 0.01:
                    tpr_name = row.name
                    break

    if not tpr_name:
        return None

    rule_info = frappe.db.get_value(
        "Pricing Rule",
        tpr_name,
        ["min_amt", "discount_amount", "discount_percentage"],
        as_dict=True,
    )
    if not rule_info:
        return None

    if header_discount <= 0 and add_disc_pct > 0:
        try:
            rule_doc = frappe.get_cached_doc("Pricing Rule", tpr_name)
            pct, amt = _get_rule_discount_values(rule_doc)
            if amt:
                header_discount = amt
            elif pct:
                base = flt(invoice_info.get("net_total") or 0) + flt(
                    invoice_info.get("discount_amount") or 0
                )
                header_discount = base * pct / 100
        except Exception:
            pass

    if header_discount <= 0:
        return None

    discount_account = frappe.db.get_value(
        "Sales Invoice Item",
        {"parent": invoice_name, "is_free_item": 0},
        "discount_account",
    )

    return {
        "rule_name": tpr_name,
        "min_amount": flt(rule_info.min_amt),
        "header_discount_amount": header_discount,
        "original_subtotal": flt(invoice_info.get("net_total") or 0) + header_discount,
        "discount_account": discount_account,
    }


@frappe.whitelist()
def prepare_return_invoice(invoice_name, pos_opening_shift=None, pos_profile=None):
    """Prepare a return invoice using ERPNext's make_sales_return.

    This uses ERPNext's standard return document creation which properly copies
    all child tables including:
    - sales_team: For correct commission reversal on returned items
    - taxes: For correct tax reversal
    - Other child tables maintained by ERPNext

    The function validates:
    - Invoice exists and is submitted (docstatus = 1)
    - Invoice is not already a return
    - Invoice belongs to the current POS Profile (when pos_profile is provided)
    - Return is within the validity period (if configured in POS Settings)

    Args:
        invoice_name: The original Sales Invoice name to create return against
        pos_opening_shift: The current POS Opening Shift name
        pos_profile: Current POS Profile — rejects invoices from other profiles

    Returns:
        dict: The prepared return invoice document with:
            - items: Only items with remaining_qty > 0 (not fully returned)
            - _original_invoice: Reference data from original invoice (payments, amounts)
            - Each item includes original_qty, already_returned, and remaining_qty
    """
    from frappe.utils import date_diff, getdate
    from frappe.query_builder.functions import Sum, Abs, Coalesce
    from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

    # Validate invoice and get fields needed for return period check
    si = frappe.qb.DocType("Sales Invoice")

    has_tpr_field = frappe.db.has_column("Sales Invoice", "posa_transaction_pricing_rule")
    select_fields = [
        si.docstatus, si.is_return, si.pos_profile, si.posting_date,
        si.is_pos, si.grand_total, si.paid_amount, si.outstanding_amount,
        si.customer, si.customer_name, si.company, si.net_total,
        si.total, si.total_taxes_and_charges, si.discount_amount,
        si.additional_discount_percentage,
        # Cần để màn hình trả hàng biết cửa hàng THỰC NHẬN bao nhiêu: hoá đơn
        # từng bị nhập thừa dòng thanh toán thì phần dư nằm ở đây, cộng hết các
        # dòng thanh toán sẽ ra số lớn hơn tiền cần hoàn (PM-TASK-00072)
        si.change_amount,
    ]
    if has_tpr_field:
        select_fields.append(si.posa_transaction_pricing_rule)

    invoice_check = (
        frappe.qb.from_(si)
        .select(*select_fields)
        .where(si.name == invoice_name)
    ).run(as_dict=True)

    if not invoice_check:
        frappe.throw(_("Invoice {0} does not exist").format(invoice_name))

    invoice_info = invoice_check[0]

    # Validate docstatus
    if invoice_info.docstatus != 1:
        frappe.throw(_("Invoice must be submitted to create a return"))

    # Check if it's already a return
    if invoice_info.is_return:
        frappe.throw(_("Cannot create return against a return invoice"))

    # Only allow returns for invoices from the current POS Profile
    if pos_profile and invoice_info.pos_profile and invoice_info.pos_profile != pos_profile:
        frappe.throw(
            _("Invoice {0} belongs to POS Profile {1}. Returns can only be processed from the same POS.").format(
                invoice_name, invoice_info.pos_profile
            )
        )

    # Check return validity period from POS Settings
    if invoice_info.pos_profile:
        return_validity_days = cint(
            frappe.db.get_value(
                "POS Settings",
                {"pos_profile": invoice_info.pos_profile},
                "return_validity_days"
            ) or 0
        )

        if return_validity_days > 0:
            days_since_invoice = date_diff(getdate(nowdate()), getdate(invoice_info.posting_date))
            if days_since_invoice > return_validity_days:
                frappe.throw(
                    _("Return period has expired. Invoice {0} was created {1} days ago. "
                      "Returns are only allowed within {2} days of purchase.").format(
                        invoice_name, days_since_invoice, return_validity_days
                    )
                )

    # Use ERPNext's make_sales_return to create properly mapped return document
    # This automatically copies sales_team, taxes, and other child tables
    return_doc = make_sales_return(invoice_name)

    # Set POS-specific fields
    if pos_opening_shift:
        return_doc.posa_pos_opening_shift = pos_opening_shift

    # Ensure POS flags are set
    return_doc.is_pos = invoice_info.is_pos
    return_doc.pos_profile = invoice_info.pos_profile

    # Aggregate quantities already returned from previous return invoices
    ret_si = frappe.qb.DocType("Sales Invoice")
    ret_item = frappe.qb.DocType("Sales Invoice Item")

    returned_qty_results = (
        frappe.qb.from_(ret_si)
        .inner_join(ret_item).on(ret_item.parent == ret_si.name)
        .select(
            Coalesce(ret_item.sales_invoice_item, ret_item.item_code).as_("key_field"),
            Sum(Abs(ret_item.qty)).as_("returned_qty")
        )
        .where(
            (ret_si.return_against == invoice_name)
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .groupby(Coalesce(ret_item.sales_invoice_item, ret_item.item_code))
    ).run(as_dict=True)

    returned_qty_map = {row["key_field"]: flt(row["returned_qty"]) for row in returned_qty_results}

    # Convert to dict and update items with remaining quantities
    return_dict = return_doc.as_dict()

    # Fetch original invoice payments for refund handling in frontend
    si_payment = frappe.qb.DocType("Sales Invoice Payment")
    payments_data = (
        frappe.qb.from_(si_payment)
        .select(
            si_payment.mode_of_payment,
            si_payment.amount,
            si_payment.base_amount,
            si_payment.account
        )
        .where(si_payment.parent == invoice_name)
    ).run(as_dict=True)

    transaction_rule_data = _build_return_transaction_rule_data(
        invoice_name, invoice_info, has_tpr_field
    )

    # Include original invoice data for reference (payments, amounts, etc.)
    return_dict["_original_invoice"] = {
        "name": invoice_name,
        "grand_total": invoice_info.grand_total,
        # Tổng tiền hàng TRƯỚC chiết khấu bill — dùng làm mẫu số để phân bổ
        # chiết khấu bill cho phần hàng trả lại (PM-TASK-00100)
        "total": flt(invoice_info.get("total") or 0),
        "paid_amount": invoice_info.paid_amount,
        "change_amount": flt(invoice_info.get("change_amount") or 0),
        "outstanding_amount": invoice_info.outstanding_amount,
        "customer": invoice_info.customer,
        "customer_name": invoice_info.customer_name,
        "posting_date": invoice_info.posting_date,
        "payments": payments_data,
        "net_total": invoice_info.net_total,
        "total_taxes_and_charges": invoice_info.total_taxes_and_charges,
        "discount_amount": flt(invoice_info.get("discount_amount") or 0),
        "additional_discount_percentage": flt(
            invoice_info.get("additional_discount_percentage") or 0
        ),
        "posa_transaction_pricing_rule": (
            invoice_info.get("posa_transaction_pricing_rule") if has_tpr_field else None
        ),
        "transaction_min_amount": (
            flt(transaction_rule_data.get("min_amount")) if transaction_rule_data else 0
        ),
        "discount_account": (
            transaction_rule_data.get("discount_account") if transaction_rule_data else None
        ),
        "transaction_rule_data": transaction_rule_data,
    }

    item_tax_map = _build_item_tax_map(return_dict.get("taxes", []))

    def process_return_item(item):
        """Process single item for return, returns None if not returnable."""
        item_ref = item.get("sales_invoice_item") or item.get("item_code")
        original_qty = abs(flt(item.get("qty", 0)))
        remaining_qty = original_qty - returned_qty_map.get(item_ref, 0)

        if remaining_qty <= 0:
            return None

        # item['rate'] is already the tax-inclusive gross rate charged
        # (copied verbatim by ERPNext's make_sales_return()) - keep it as
        # `gross_rate` for the submission. net_rate/discount_per_unit/
        # tax_per_unit below are for display only; do NOT put net_rate back
        # into "rate" - that silently drops the tax portion from the refund.
        price_list_rate = flt(item.get("price_list_rate") or item.get("rate"), 3)
        gross_rate = flt(item.get("rate"), 3)
        net_rate = flt(item.get("net_rate") or item.get("rate"), 3)
        discount_per_unit = flt(price_list_rate - net_rate, 3)
        tax_per_unit = flt(item_tax_map.get(item.get("item_code"), 0) / original_qty, 3) if original_qty else 0

        return {
            **item,
            "original_qty": original_qty,
            "already_returned": original_qty - remaining_qty,
            "remaining_qty": remaining_qty,
            "qty": -remaining_qty,
            "price_list_rate": price_list_rate,
            "rate": gross_rate,
            "net_rate": net_rate,
            "discount_per_unit": discount_per_unit,
            "amount": flt(gross_rate * -remaining_qty, 3),
            "tax_per_unit": tax_per_unit,
            "rate_with_tax": flt(net_rate + tax_per_unit, 3),
        }

    return_dict["items"] = [
        processed for item in return_dict.get("items", [])
        if (processed := process_return_item(item)) is not None
    ]

    # Annotate items with free item pairing for frontend enforcement (Option A)
    _compute_free_item_linkage(return_dict["items"], invoice_name)

    # Check if all items have been fully returned
    if not return_dict["items"]:
        frappe.throw(_("All items from this invoice have already been returned"))

    return return_dict


@frappe.whitelist()
def search_invoices_for_return(
    invoice_name=None,
    company=None,
    customer_name=None,
    customer_id=None,
    mobile_no=None,
    from_date=None,
    to_date=None,
    min_amount=None,
    max_amount=None,
    page=1,
    doctype="Sales Invoice",
):
    """Search for invoices that can be returned with pagination.

    Supports filtering by:
    - invoice_name: Partial match on invoice number
    - company: Exact match
    - customer_name, customer_id, mobile_no: Partial match (OR condition)
    - from_date, to_date: Date range
    - min_amount, max_amount: Amount range

    Returns invoices with their items adjusted to show remaining returnable quantities.
    """
    from frappe.query_builder.functions import Sum, Abs, Count

    page = cint(page) or 1
    page_length = 100
    start = (page - 1) * page_length

    # Build main invoice query
    si = frappe.qb.DocType(doctype)

    # Start building the query
    query = (
        frappe.qb.from_(si)
        .select(
            si.name,
            si.customer,
            si.customer_name,
            si.posting_date,
            si.grand_total,
            si.status
        )
        .where(
            (si.docstatus == 1)
            & (si.is_return == 0)
        )
        .orderby(si.posting_date, order=frappe.qb.desc)
        .orderby(si.name, order=frappe.qb.desc)
        .limit(page_length)
        .offset(start)
    )

    # Add company filter
    if company:
        query = query.where(si.company == company)

    # Add invoice name filter
    if invoice_name:
        query = query.where(si.name.like(f"%{invoice_name}%"))

    # Add date range filters
    if from_date and to_date:
        query = query.where(si.posting_date.between(from_date, to_date))
    elif from_date:
        query = query.where(si.posting_date >= from_date)
    elif to_date:
        query = query.where(si.posting_date <= to_date)

    # Add amount filters
    if min_amount and max_amount:
        query = query.where(si.grand_total.between(float(min_amount), float(max_amount)))
    elif min_amount:
        query = query.where(si.grand_total >= float(min_amount))
    elif max_amount:
        query = query.where(si.grand_total <= float(max_amount))

    # Search customers matching any of the provided criteria (OR logic)
    if customer_name or customer_id or mobile_no:
        cust = frappe.qb.DocType("Customer")
        cust_query = frappe.qb.from_(cust).select(cust.name).limit(100)

        # Build OR conditions for customer search
        cust_conditions = []
        if customer_name:
            cust_conditions.append(cust.customer_name.like(f"%{customer_name}%"))
        if customer_id:
            cust_conditions.append(cust.name.like(f"%{customer_id}%"))
        if mobile_no:
            cust_conditions.append(cust.mobile_no.like(f"%{mobile_no}%"))

        # Combine with OR
        if cust_conditions:
            combined_condition = cust_conditions[0]
            for cond in cust_conditions[1:]:
                combined_condition = combined_condition | cond
            cust_query = cust_query.where(combined_condition)

        customers = cust_query.run(as_dict=True)
        customer_ids = [c.name for c in customers]

        if customer_ids:
            query = query.where(si.customer.isin(customer_ids))
        else:
            return {"invoices": [], "has_more": False}

    # Execute main query
    invoices_list = query.run(as_dict=True)

    if not invoices_list:
        return {"invoices": [], "has_more": False}

    invoice_names = [inv["name"] for inv in invoices_list]

    # Count total matching invoices for pagination
    count_query = (
        frappe.qb.from_(si)
        .select(Count(si.name).as_("total"))
        .where(
            (si.docstatus == 1)
            & (si.is_return == 0)
        )
    )

    # Re-apply the same filters for count
    if company:
        count_query = count_query.where(si.company == company)
    if invoice_name:
        count_query = count_query.where(si.name.like(f"%{invoice_name}%"))
    if from_date and to_date:
        count_query = count_query.where(si.posting_date.between(from_date, to_date))
    elif from_date:
        count_query = count_query.where(si.posting_date >= from_date)
    elif to_date:
        count_query = count_query.where(si.posting_date <= to_date)
    if min_amount and max_amount:
        count_query = count_query.where(si.grand_total.between(float(min_amount), float(max_amount)))
    elif min_amount:
        count_query = count_query.where(si.grand_total >= float(min_amount))
    elif max_amount:
        count_query = count_query.where(si.grand_total <= float(max_amount))
    if customer_name or customer_id or mobile_no:
        if customer_ids:
            count_query = count_query.where(si.customer.isin(customer_ids))

    count_result = count_query.run(as_dict=True)
    total_count = count_result[0].total if count_result else 0

    # Batch fetch returned quantities for all invoices in current page
    ret_si = frappe.qb.DocType(doctype)
    ret_item = frappe.qb.DocType(f"{doctype} Item")

    returned_qty_results = (
        frappe.qb.from_(ret_si)
        .inner_join(ret_item).on(ret_item.parent == ret_si.name)
        .select(
            ret_si.return_against.as_("invoice_name"),
            ret_item.item_code,
            Sum(Abs(ret_item.qty)).as_("returned_qty")
        )
        .where(
            (ret_si.return_against.isin(invoice_names))
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .groupby(ret_si.return_against, ret_item.item_code)
    ).run(as_dict=True)

    # Build a map of invoice_name -> {item_code: returned_qty}
    returned_qty_map = {}
    for row in returned_qty_results:
        inv_name = row["invoice_name"]
        if inv_name not in returned_qty_map:
            returned_qty_map[inv_name] = {}
        returned_qty_map[inv_name][row["item_code"]] = flt(row["returned_qty"])

    # Batch fetch all items for invoices in current page
    si_item = frappe.qb.DocType(f"{doctype} Item")
    all_items = (
        frappe.qb.from_(si_item)
        .select(
            si_item.parent,
            si_item.name,
            si_item.item_code,
            si_item.item_name,
            si_item.qty,
            si_item.rate,
            si_item.amount,
            si_item.stock_qty,
            si_item.uom,
            si_item.warehouse
        )
        .where(si_item.parent.isin(invoice_names))
        .orderby(si_item.idx)
    ).run(as_dict=True)

    # Group items by parent invoice
    items_by_invoice = {}
    for item in all_items:
        parent = item["parent"]
        if parent not in items_by_invoice:
            items_by_invoice[parent] = []
        items_by_invoice[parent].append(item)

    # Process and return results
    data = []
    for invoice in invoices_list:
        inv_name = invoice["name"]
        returned_qty = returned_qty_map.get(inv_name, {})
        items = items_by_invoice.get(inv_name, [])

        # Calculate remaining quantities
        filtered_items = []
        for item in items:
            already_returned = returned_qty.get(item["item_code"], 0)
            remaining_qty = flt(item["qty"]) - already_returned

            if remaining_qty > 0:
                new_item = item.copy()
                new_item["qty"] = remaining_qty
                new_item["amount"] = remaining_qty * flt(item["rate"])
                if item.get("stock_qty") and item.get("qty"):
                    new_item["stock_qty"] = flt(item["stock_qty"]) / flt(item["qty"]) * remaining_qty
                filtered_items.append(frappe._dict(new_item))

        # Only include invoices with returnable items
        if filtered_items or not returned_qty:
            invoice_data = frappe._dict(invoice)
            invoice_data["items"] = filtered_items if filtered_items else items
            data.append(invoice_data)

    # Check if there are more results
    has_more = (start + page_length) < total_count

    return {"invoices": data, "has_more": has_more}


# ==========================================
# Legacy/Helper Functions
# ==========================================


def _get_rule_discount_values(rule_doc):
    """Discount %/amount from Pricing Rule or its Promotional Scheme slab."""
    pct = flt(rule_doc.discount_percentage)
    amt = flt(rule_doc.discount_amount)

    if (pct or amt) or not rule_doc.get("promotional_scheme"):
        return pct, amt

    slab = frappe.db.sql(
        """
        SELECT discount_percentage, discount_amount
        FROM `tabPromotional Scheme Price Discount`
        WHERE parent = %s AND disable = 0
        ORDER BY min_amount ASC, min_qty ASC
        LIMIT 1
        """,
        rule_doc.promotional_scheme,
        as_dict=True,
    )
    if slab:
        pct = flt(slab[0].get("discount_percentage"))
        amt = flt(slab[0].get("discount_amount"))

    return pct, amt


def _fetch_transaction_pricing_rules(company, selected_offer_names=None):
    """Load Transaction apply_on pricing rules.

    Non-coupon-based rules are always fetched (auto-applied by ERPNext regardless of selection).
    Coupon-based rules are only fetched when explicitly selected.
    """
    base_filters = {
        "apply_on": "Transaction",
        "disable": 0,
        "selling": 1,
        "company": company,
        "price_or_product_discount": "Price",
    }

    # Always include auto-applicable (non-coupon-based) transaction rules
    auto_filters = {**base_filters, "coupon_code_based": 0}
    auto_rules = frappe.get_all(
        "Pricing Rule",
        filters=auto_filters,
        fields=["*"],
        order_by="priority desc, name asc",
    )

    # Also include explicitly selected coupon-based rules
    coupon_rules = []
    if selected_offer_names:
        coupon_filters = {
            **base_filters,
            "coupon_code_based": 1,
            "name": ["in", list(selected_offer_names)],
        }
        coupon_rules = frappe.get_all(
            "Pricing Rule",
            filters=coupon_filters,
            fields=["*"],
            order_by="priority desc, name asc",
        )

    seen = set()
    merged = []
    for r in auto_rules + coupon_rules:
        if r.name not in seen:
            seen.add(r.name)
            merged.append(r)
    merged.sort(key=lambda r: (-cint(r.get("priority") or 0), r.name))
    return merged


def _resolve_transaction_pricing_rule(doc, company, selected_offer_names, discount_pct, discount_amt):
    """Match applied header discount to a Transaction pricing rule name."""
    if not discount_pct and not discount_amt:
        return None

    if selected_offer_names:
        for rule_name in selected_offer_names:
            try:
                rule = frappe.get_cached_doc("Pricing Rule", rule_name)
            except Exception:
                continue
            if rule.apply_on != "Transaction" or rule.coupon_code_based:
                continue
            if discount_pct and flt(rule.discount_percentage) == flt(discount_pct):
                return rule.name
            if discount_amt and flt(rule.discount_amount) == flt(discount_amt):
                return rule.name

    if not erpnext_get_other_conditions:
        return None

    conditions = "apply_on = 'Transaction'"
    values = {}
    conditions = erpnext_get_other_conditions(conditions, values, doc)

    rules = frappe.db.sql(
        f"""
        SELECT name, discount_percentage, discount_amount, priority
        FROM `tabPricing Rule`
        WHERE {conditions} AND disable = 0
        ORDER BY priority DESC, name
        """,
        values,
        as_dict=True,
    )

    for rule in rules:
        if selected_offer_names and rule.name not in selected_offer_names:
            continue
        if discount_pct and flt(rule.discount_percentage) == flt(discount_pct):
            return rule.name
        if discount_amt and flt(rule.discount_amount) == flt(discount_amt):
            return rule.name

    return None


def _build_invoice_preview_item_row(item, profile):
    """Build Sales Invoice Item row for ERPNext tax/discount preview."""
    qty = flt(item.get("qty") or item.get("quantity") or 0)
    row = {
        "doctype": "Sales Invoice Item",
        "item_code": item.get("item_code"),
        "item_name": item.get("item_name"),
        "qty": qty,
        "rate": flt(item.get("rate") or item.get("price_list_rate")),
        "price_list_rate": flt(item.get("price_list_rate") or item.get("rate")),
        "discount_percentage": flt(item.get("discount_percentage")),
        "discount_amount": flt(item.get("discount_amount")),
        "pricing_rules": item.get("pricing_rules") or "",
        "uom": item.get("uom"),
        "conversion_factor": flt(item.get("conversion_factor") or 1) or 1,
        "warehouse": item.get("warehouse") or profile.warehouse,
    }
    if item.get("item_tax_template"):
        row["item_tax_template"] = item.get("item_tax_template")
    if item.get("item_tax_rate"):
        row["item_tax_rate"] = item.get("item_tax_rate")
    return row


def _apply_transaction_pricing_rules(
    pricing_args, prepared_items, profile, invoice, selected_offer_names
):
    """Evaluate Transaction-level pricing rules (additional invoice discount)."""
    if not prepared_items:
        return frappe._dict()

    doc_items = []
    for item in prepared_items:
        qty = flt(item.get("qty") or item.get("quantity") or 0)
        if not item.get("item_code") or qty <= 0:
            continue
        doc_items.append(_build_invoice_preview_item_row(item, profile))

    if not doc_items:
        return frappe._dict()

    doc = frappe.get_doc(
        {
            "doctype": invoice.get("doctype") or "Sales Invoice",
            "company": pricing_args.get("company"),
            "customer": pricing_args.get("customer"),
            "customer_group": pricing_args.get("customer_group"),
            "territory": pricing_args.get("territory"),
            "currency": pricing_args.get("currency"),
            "conversion_rate": pricing_args.get("conversion_rate") or 1,
            "selling_price_list": pricing_args.get("price_list"),
            "posting_date": pricing_args.get("posting_date"),
            "posting_time": pricing_args.get("posting_time"),
            "transaction_date": pricing_args.get("transaction_date")
            or pricing_args.get("posting_date"),
            "is_pos": 1,
            "coupon_code": invoice.get("coupon_code"),
            "items": doc_items,
        }
    )
    doc.flags.ignore_permissions = True

    applied_rule_name = None

    try:
        doc.set_missing_values()
        doc.calculate_taxes_and_totals()

        company = pricing_args.get("company")
        candidates = _fetch_transaction_pricing_rules(company, selected_offer_names)

        if candidates:
            from erpnext.accounts.doctype.pricing_rule.utils import (
                filter_pricing_rule_based_on_condition,
                filter_pricing_rules_for_qty_amount,
            )

            try:
                from pos_next.pricing_rule_time_window import (
                    filter_pricing_rules_by_pos_time_window,
                )

                candidates = filter_pricing_rules_by_pos_time_window(
                    candidates, pricing_args, doc
                )
            except Exception:
                pass

            candidates = filter_pricing_rules_for_qty_amount(
                doc.total_qty, doc.total, candidates
            )
            candidates = filter_pricing_rule_based_on_condition(candidates, doc) or []

            for rule_row in candidates:
                rule_doc = (
                    rule_row
                    if isinstance(rule_row, frappe.model.document.Document)
                    else frappe.get_cached_doc("Pricing Rule", rule_row.get("name"))
                )
                if rule_doc.coupon_code_based and not _coupon_unlocks_rule(
                    doc.get("coupon_code"), rule_doc, pricing_args
                ):
                    continue

                # _fetch_transaction_pricing_rules() loads every Transaction rule of
                # the company and the filters above only cover qty/amount/condition,
                # so a rule limited to one customer group would otherwise be granted
                # to everyone (PM-TASK-00033 follow-up). qty/amount is already
                # filtered above against the real doc totals — only the customer
                # scope is missing.
                if not _rule_applicable_for_matches(rule_doc, pricing_args):
                    continue

                pct, amt = _get_rule_discount_values(rule_doc)
                if not pct and not amt:
                    continue

                if rule_doc.apply_discount_on:
                    doc.apply_discount_on = rule_doc.apply_discount_on

                if pct:
                    doc.additional_discount_percentage = pct
                if amt:
                    doc.discount_amount = amt

                doc.calculate_taxes_and_totals()
                applied_rule_name = rule_doc.name
                break

        # Fallback: ERPNext's bundled transaction applier
        if not applied_rule_name and erpnext_apply_pricing_rule_on_transaction:
            erpnext_apply_pricing_rule_on_transaction(doc)
            applied_rule_name = _resolve_transaction_pricing_rule(
                doc,
                company,
                selected_offer_names,
                flt(doc.get("additional_discount_percentage")),
                flt(doc.get("discount_amount")),
            )

            # ERPNext checks the coupon-to-rule link here but not the coupon's
            # validity, so an expired or fully-redeemed coupon still releases the
            # discount (PM-TASK-00039). Undo it when our own check disagrees.
            if applied_rule_name:
                try:
                    applied_rule = frappe.get_cached_doc("Pricing Rule", applied_rule_name)
                except Exception:
                    applied_rule = None
                if (
                    applied_rule
                    and applied_rule.coupon_code_based
                    and not _coupon_unlocks_rule(
                        doc.get("coupon_code"), applied_rule, pricing_args
                    )
                ):
                    doc.additional_discount_percentage = 0
                    doc.discount_amount = 0
                    doc.calculate_taxes_and_totals()
                    applied_rule_name = None

        # Last resort: apply selected Transaction rules directly (POS preview)
        if not applied_rule_name and selected_offer_names:
            for rule_name in selected_offer_names:
                try:
                    rule_doc = frappe.get_cached_doc("Pricing Rule", rule_name)
                except Exception:
                    continue
                if rule_doc.apply_on != "Transaction" or rule_doc.coupon_code_based:
                    continue

                pct, amt = _get_rule_discount_values(rule_doc)
                if not pct and not amt:
                    continue

                # This branch bypasses the qty/amount filtering the `candidates`
                # path above already does, so it has to do its own.
                if not _rule_eligible_for_forced_discount(
                    rule_doc, prepared_items, pricing_args
                ):
                    continue

                if rule_doc.apply_discount_on:
                    doc.apply_discount_on = rule_doc.apply_discount_on
                if pct:
                    doc.additional_discount_percentage = pct
                if amt:
                    doc.discount_amount = amt

                doc.calculate_taxes_and_totals()
                applied_rule_name = rule_doc.name
                break

    except Exception as e:
        frappe.log_error(
            frappe.get_traceback(),
            "Apply Offers Transaction",
        )
        return frappe._dict()

    discount_pct = flt(doc.get("additional_discount_percentage"))
    discount_amt = flt(doc.get("discount_amount"))

    line_net = _compute_line_net_from_prepared_items(prepared_items)

    if not discount_pct and not discount_amt:
        return frappe._dict()

    if not applied_rule_name:
        applied_rule_name = _resolve_transaction_pricing_rule(
            doc,
            pricing_args.get("company"),
            selected_offer_names,
            discount_pct,
            discount_amt,
        )

    if (
        selected_offer_names
        and applied_rule_name
        and applied_rule_name not in selected_offer_names
    ):
        # Chỉ bỏ qua rule coupon-based (cần chọn thủ công).
        # Rule không phải coupon-based thì luôn auto-apply dù không trong selected_offer_names.
        try:
            is_coupon = frappe.db.get_value("Pricing Rule", applied_rule_name, "coupon_code_based")
        except Exception:
            is_coupon = False
        if is_coupon:
            return frappe._dict()

    return frappe._dict(
        additional_discount_percentage=discount_pct,
        additional_discount_amount=discount_amt,
        apply_discount_on=doc.get("apply_discount_on"),
        transaction_pricing_rule=applied_rule_name,
    )


def _compute_line_net_from_prepared_items(prepared_items):
    """Sum of line nets after item-level discounts (ERPNext net total before additional discount)."""
    line_net = 0
    for item in prepared_items:
        qty = flt(item.get("qty") or item.get("quantity") or 0)
        if qty <= 0:
            continue
        price_list_rate = flt(item.get("price_list_rate") or item.get("rate") or 0)
        line_discount = flt(item.get("discount_amount") or 0)
        if line_discount:
            line_net += price_list_rate * qty - line_discount
        else:
            line_net += flt(item.get("amount") or 0) or price_list_rate * qty
    return flt(line_net)


def _cart_matches_pricing_rule(rule_doc, prepared_items):
    """Whether any cart line matches a non-Transaction pricing rule."""
    if rule_doc.apply_on == "Transaction":
        return True

    item_codes = {cstr(i.get("item_code")) for i in prepared_items if i.get("item_code")}

    if rule_doc.apply_on == "Item Code":
        rule_codes = {cstr(row.item_code) for row in (rule_doc.items or [])}
        return bool(item_codes & rule_codes)

    if rule_doc.apply_on == "Item Group":
        from erpnext.accounts.doctype.pricing_rule.utils import get_pricing_rule_items

        rule_groups = set(get_pricing_rule_items(rule_doc) or [])
        if not rule_groups:
            rule_groups = {cstr(row.item_group) for row in (rule_doc.item_groups or [])}
        for item in prepared_items:
            if cstr(item.get("item_group")) in rule_groups:
                return True
        return False

    if rule_doc.apply_on == "Brand":
        rule_brands = {cstr(row.brand) for row in (rule_doc.brands or [])}
        for item in prepared_items:
            if cstr(item.get("brand")) in rule_brands:
                return True
        return False

    return False


def _coupon_unlocks_rule(coupon_code, rule_doc, pricing_args=None):
    """Whether the coupon entered on the cart actually releases this rule.

    A ``coupon_code_based`` Pricing Rule is meant to stay locked until a coupon
    that POINTS AT IT is presented. POS used to accept any non-empty string, so
    a coupon belonging to another promotion — or a made-up code sent straight to
    the API — handed out the rule's discount (PM-TASK-00039).

    Both coupon doctypes are honoured: ERPNext's own ``Coupon Code`` (which the
    Pricing Rule is designed around) and this app's ``POS Coupon``, whose
    ``pricing_rule`` field expresses the same link. A coupon with no link is a
    standalone discount and releases nothing.
    """
    code = cstr(coupon_code).strip()
    if not code:
        return False

    # ERPNext Coupon Code — validate_coupon_code() checks dates and usage limits
    # and throws when the coupon is not usable.
    if frappe.db.table_exists("Coupon Code"):
        linked = frappe.db.get_value(
            "Coupon Code",
            {"coupon_code": code},
            ["name", "pricing_rule"],
            as_dict=True,
        )
        if linked and linked.pricing_rule == rule_doc.name:
            try:
                from erpnext.accounts.doctype.pricing_rule.utils import (
                    validate_coupon_code,
                )

                validate_coupon_code(linked.name)
                return True
            except Exception:
                return False

    # POS Coupon — reuse the app's own validation (disabled / dates / usage /
    # company / customer) instead of re-implementing it here.
    pos_coupon = frappe.db.get_value(
        "POS Coupon",
        {"coupon_code": code.upper()},
        ["name", "pricing_rule"],
        as_dict=True,
    )
    if not pos_coupon or pos_coupon.pricing_rule != rule_doc.name:
        return False

    try:
        from pos_next.pos_next.doctype.pos_coupon.pos_coupon import check_coupon_code

        result = check_coupon_code(
            code,
            customer=(pricing_args or {}).get("customer"),
            company=(pricing_args or {}).get("company"),
        )
        return bool(result.get("coupon"))
    except Exception:
        frappe.log_error(frappe.get_traceback(), "POS Coupon Rule Unlock")
        return False


def _rule_scoped_cart_rows(rule_doc, prepared_items):
    """Cart lines that fall inside a rule's apply_on scope."""
    rows = [
        item
        for item in prepared_items
        if item.get("item_code") and flt(item.get("qty") or item.get("quantity") or 0) > 0
    ]

    if rule_doc.apply_on == "Transaction":
        return rows

    if rule_doc.apply_on == "Item Code":
        codes = {cstr(row.item_code) for row in (rule_doc.items or [])}
        return [r for r in rows if cstr(r.get("item_code")) in codes]

    if rule_doc.apply_on == "Item Group":
        from erpnext.accounts.doctype.pricing_rule.utils import get_pricing_rule_items

        groups = set(get_pricing_rule_items(rule_doc) or [])
        if not groups:
            groups = {cstr(row.item_group) for row in (rule_doc.item_groups or [])}
        return [r for r in rows if cstr(r.get("item_group")) in groups]

    if rule_doc.apply_on == "Brand":
        brands = {cstr(row.brand) for row in (rule_doc.brands or [])}
        return [r for r in rows if cstr(r.get("brand")) in brands]

    return []


def _rule_applicable_for_matches(rule_doc, pricing_args):
    """Whether a rule scoped by ``applicable_for`` matches this transaction.

    ERPNext enforces this inside get_pricing_rules() before its engine ever sees
    the rule. The POS forced-discount path below never reaches that engine, so it
    has to check for itself — otherwise a promo restricted to one customer is
    handed to every customer.

    When the scope cannot be verified from the POS payload (Sales Partner,
    Campaign — the cart never carries them) we refuse rather than guess: granting
    money on an unverifiable condition is the one outcome we must not risk.
    """
    applicable_for = rule_doc.get("applicable_for")
    if not applicable_for:
        return True

    fieldname = frappe.scrub(applicable_for)
    expected = rule_doc.get(fieldname)
    if not expected:
        return True

    actual = pricing_args.get(fieldname)
    if not actual:
        return False

    if cstr(actual) == cstr(expected):
        return True

    # Customer Group and Territory are trees: a rule on the parent covers children.
    if fieldname in ("customer_group", "territory"):
        doctype = "Customer Group" if fieldname == "customer_group" else "Territory"
        try:
            from frappe.utils.nestedset import get_descendants_of

            return cstr(actual) in (get_descendants_of(doctype, expected) or [])
        except Exception:
            return False

    return False


def _rule_qty_amount_satisfied(rule_doc, prepared_items, pricing_args):
    """Whether the cart satisfies the rule's own min/max qty and amount.

    ERPNext checks this in filter_pricing_rules_for_qty_amount() while its engine
    walks each line. A rule the engine deliberately refused must not then be paid
    out invoice-wide — without this a "buy 2-3 get 20%" rule pays out at qty 1 and
    at qty 5 alike (PM-TASK-00031 follow-up).

    Aggregation follows the rule's own semantics: mixed_conditions / is_cumulative
    / Transaction rules measure the whole matching set, everything else is judged
    per line exactly as the engine judges it.
    """
    from erpnext.accounts.doctype.pricing_rule.utils import (
        filter_pricing_rules_for_qty_amount,
    )

    if not (
        flt(rule_doc.min_qty)
        or flt(rule_doc.max_qty)
        or flt(rule_doc.min_amt)
        or flt(rule_doc.max_amt)
    ):
        return True

    rows = _rule_scoped_cart_rows(rule_doc, prepared_items)
    if not rows:
        return False

    rule_args = [
        frappe._dict(
            {
                "name": rule_doc.name,
                "min_qty": flt(rule_doc.min_qty),
                "max_qty": flt(rule_doc.max_qty),
                "min_amt": flt(rule_doc.min_amt),
                "max_amt": flt(rule_doc.max_amt),
            }
        )
    ]

    def _qty_amt(row):
        qty = flt(row.get("qty") or row.get("quantity") or 0)
        stock_qty = qty * (flt(row.get("conversion_factor") or 1) or 1)
        rate = flt(row.get("price_list_rate") or row.get("rate") or 0)
        return stock_qty, stock_qty * rate

    aggregate = (
        rule_doc.apply_on == "Transaction"
        or rule_doc.mixed_conditions
        or rule_doc.is_cumulative
    )

    if aggregate:
        total_qty = total_amt = 0
        for row in rows:
            qty, amt = _qty_amt(row)
            total_qty += qty
            total_amt += amt

        if rule_doc.is_cumulative:
            # Cumulative rules also count qty already invoiced in the valid period.
            from erpnext.accounts.doctype.pricing_rule.utils import (
                get_qty_amount_data_for_cumulative,
                get_pricing_rule_items,
            )

            past = get_qty_amount_data_for_cumulative(
                rule_doc, pricing_args, get_pricing_rule_items(rule_doc) or []
            )
            if past:
                total_qty += flt(past[0])
                total_amt += flt(past[1])

        return bool(
            filter_pricing_rules_for_qty_amount(total_qty, total_amt, rule_args)
        )

    for row in rows:
        qty, amt = _qty_amt(row)
        if filter_pricing_rules_for_qty_amount(qty, amt, rule_args):
            return True

    return False


def _rule_eligible_for_forced_discount(rule_doc, prepared_items, pricing_args):
    """Gate for the two paths that hand a rule's discount to the whole invoice
    without ERPNext's engine having agreed to it."""
    try:
        if not _rule_applicable_for_matches(rule_doc, pricing_args):
            return False
        return _rule_qty_amount_satisfied(rule_doc, prepared_items, pricing_args)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Apply Offers Rule Eligibility")
        # Cannot verify -> do not grant the discount.
        return False


def _supplement_additional_discount_for_unapplied(
    pricing_args,
    prepared_items,
    profile,
    invoice,
    selected_offer_names,
    applied_rules,
    existing_result=None,
):
    """
    When a selected rule did not win at item-level (priority), still apply it as
    Additional Discount on the invoice — matches ERPNext POS invoice behaviour.
    """
    if not selected_offer_names:
        return existing_result or frappe._dict()

    from pos_next.pricing_rule_time_window import is_pricing_rule_in_time_window

    if existing_result and existing_result.get("transaction_pricing_rule"):
        return existing_result

    missing = [name for name in selected_offer_names if name not in applied_rules]
    if not missing:
        return existing_result or frappe._dict()

    for rule_name in sorted(missing, key=lambda n: cint(
        frappe.db.get_value("Pricing Rule", n, "priority") or 0
    ), reverse=True):
        try:
            rule_doc = frappe.get_cached_doc("Pricing Rule", rule_name)
        except Exception:
            continue

        if not is_pricing_rule_in_time_window(rule_doc, pricing_args):
            continue

        if rule_doc.coupon_code_based:
            continue

        pct, amt = _get_rule_discount_values(rule_doc)
        if not pct and not amt:
            continue

        if not _cart_matches_pricing_rule(rule_doc, prepared_items):
            continue

        # ERPNext refused this rule at item level. That can mean "lost on
        # priority" (fine to fall back to an invoice discount) or "cart does not
        # qualify" (must NOT be paid out). Only the second case is filtered here.
        if not _rule_eligible_for_forced_discount(rule_doc, prepared_items, pricing_args):
            continue

        doc_items = []
        for item in prepared_items:
            qty = flt(item.get("qty") or item.get("quantity") or 0)
            if not item.get("item_code") or qty <= 0:
                continue
            doc_items.append(
                {
                    "doctype": "Sales Invoice Item",
                    "item_code": item.get("item_code"),
                    "qty": qty,
                    "rate": flt(item.get("rate") or item.get("price_list_rate")),
                    "price_list_rate": flt(item.get("price_list_rate") or item.get("rate")),
                    "discount_percentage": flt(item.get("discount_percentage")),
                    "discount_amount": flt(item.get("discount_amount")),
                    "pricing_rules": item.get("pricing_rules") or "",
                    "uom": item.get("uom"),
                    "conversion_factor": flt(item.get("conversion_factor") or 1) or 1,
                    "warehouse": item.get("warehouse") or profile.warehouse,
                }
            )

        if not doc_items:
            continue

        doc = frappe.get_doc(
            {
                "doctype": invoice.get("doctype") or "Sales Invoice",
                "company": pricing_args.get("company"),
                "customer": pricing_args.get("customer"),
                "customer_group": pricing_args.get("customer_group"),
                "territory": pricing_args.get("territory"),
                "currency": pricing_args.get("currency"),
                "conversion_rate": pricing_args.get("conversion_rate") or 1,
                "selling_price_list": pricing_args.get("price_list"),
                "posting_date": pricing_args.get("posting_date"),
                "is_pos": 1,
                "items": doc_items,
            }
        )
        line_net = _compute_line_net_from_prepared_items(prepared_items)
        if not line_net:
            continue

        apply_on = rule_doc.apply_discount_on or "Net Total"

        if pct:
            discount_amt = flt(line_net * pct / 100)
            discount_pct = pct
        elif amt:
            discount_amt = flt(amt)
            discount_pct = flt((discount_amt / line_net) * 100) if line_net else 0
        else:
            continue

        return frappe._dict(
            additional_discount_percentage=discount_pct,
            additional_discount_amount=discount_amt,
            apply_discount_on=apply_on,
            transaction_pricing_rule=rule_doc.name,
        )

    return existing_result or frappe._dict()


def _preview_cart_totals(pricing_args, prepared_items, profile, invoice, transaction_result=None):
    """ERPNext calculate_taxes_and_totals preview so POS matches submitted Sales Invoice."""
    doc_items = []
    for item in prepared_items:
        qty = flt(item.get("qty") or item.get("quantity") or 0)
        if not item.get("item_code") or qty <= 0:
            continue
        doc_items.append(_build_invoice_preview_item_row(item, profile))

    if not doc_items:
        return {}

    doc = frappe.get_doc(
        {
            "doctype": invoice.get("doctype") or "Sales Invoice",
            "company": pricing_args.get("company"),
            "customer": pricing_args.get("customer"),
            "customer_group": pricing_args.get("customer_group"),
            "territory": pricing_args.get("territory"),
            "currency": pricing_args.get("currency"),
            "conversion_rate": pricing_args.get("conversion_rate") or 1,
            "selling_price_list": pricing_args.get("price_list"),
            "posting_date": pricing_args.get("posting_date"),
            "is_pos": 1,
            "coupon_code": invoice.get("coupon_code"),
            "items": doc_items,
        }
    )
    doc.flags.ignore_permissions = True

    if transaction_result:
        apply_on = transaction_result.get("apply_discount_on")
        pct = flt(transaction_result.get("additional_discount_percentage"))
        amt = flt(transaction_result.get("additional_discount_amount"))
        if apply_on:
            doc.apply_discount_on = apply_on
        doc.additional_discount_percentage = 0
        doc.discount_amount = 0
        # Let ERPNext derive discount_amount from apply_discount_on + percentage
        if pct:
            doc.additional_discount_percentage = pct
        elif amt:
            doc.discount_amount = amt

    try:
        doc.set_missing_values()
        doc.calculate_taxes_and_totals()
    except Exception:
        frappe.log_error(frappe.get_traceback(), "POS Preview Cart Totals")
        return {}

    return {
        "net_total": flt(doc.net_total),
        "grand_total": flt(doc.grand_total),
        "rounded_total": flt(doc.rounded_total or doc.grand_total),
        "total_tax": flt(doc.total_taxes_and_charges),
        "discount_amount": flt(doc.discount_amount),
        "additional_discount_percentage": flt(doc.additional_discount_percentage),
    }


def _deduplicate_free_item_rows(free_items):
    """One free line per (free_item_code, pricing_rule), matching ERPNext Sales Invoice.

    ERPNext's apply_pricing_rule_for_free_items builds
    {(item_code, pricing_rules): row} before appending to the document. POS evaluates
    pricing per cart line, so the same product rule can appear on every matching item
    (e.g. rule lists Test 1 + Test 2 → one Test 3 gift, not one per trigger line).
    """
    if not free_items:
        return []

    merged = {}
    order = []

    for row in free_items:
        if not row:
            continue

        item_code = row.get("item_code")
        if not item_code:
            continue

        rule_name = row.get("pricing_rules") or ""
        key = (item_code, rule_name)

        if key not in merged:
            order.append(key)
            merged[key] = row
            continue

        # Same free gift from multiple trigger lines — keep the first row (qty already
        # computed by ERPNext for that rule; do not sum duplicates).
        existing_qty = flt(merged[key].get("qty"))
        new_qty = flt(row.get("qty"))
        if new_qty > existing_qty:
            merged[key] = row

    return [merged[key] for key in order]


def _build_apply_offers_response(
    prepared_items,
    free_items,
    applied_rules,
    transaction_result=None,
    preview_totals=None,
):
    response = {
        "items": [dict(item) for item in prepared_items],
        "free_items": [dict(item) for item in free_items],
        "applied_pricing_rules": sorted(applied_rules),
    }

    if transaction_result:
        response["additional_discount_percentage"] = flt(
            transaction_result.get("additional_discount_percentage")
        )
        response["additional_discount_amount"] = flt(
            transaction_result.get("additional_discount_amount")
        )
        response["apply_discount_on"] = transaction_result.get("apply_discount_on")
        response["transaction_pricing_rule"] = transaction_result.get(
            "transaction_pricing_rule"
        )

    if preview_totals:
        response["preview_totals"] = preview_totals

    return response


@frappe.whitelist()
def apply_offers(invoice_data, selected_offers=None):
    """Calculate and apply promotional offers using ERPNext Pricing Rules.

    Args:
            invoice_data (str | dict): Sales Invoice payload used for offer evaluation.
            selected_offers (str | list | None): Optional collection of Pricing Rule names.
                    When provided, results are filtered to only include these rules.
                    ERPNext handles all conflict resolution based on priority.
    """
    try:
        if isinstance(invoice_data, str):
            invoice_data = json.loads(invoice_data or "{}")

        invoice = frappe._dict(invoice_data or {})
        items = invoice.get("items") or []

        if isinstance(selected_offers, str):
            try:
                selected_offers = json.loads(selected_offers)
            except ValueError:
                selected_offers = [selected_offers]

        if isinstance(selected_offers, (list, tuple, set)):
            selected_offer_names = {
                cstr(name) for name in selected_offers if cstr(name)
            }
        else:
            selected_offer_names = set()

        if not items:
            return {"items": []}

        if not invoice.get("pos_profile") or not erpnext_apply_pricing_rule:
            # Either no POS profile supplied or ERPNext promotional engine unavailable
            return {"items": items}

        profile = frappe.get_cached_doc("POS Profile", invoice.get("pos_profile"))

        # Batch fetch all item details in a single query (reduces N queries to 1)
        item_codes = list({item.get("item_code") for item in items if item.get("item_code")})
        item_details_map = {}
        if item_codes:
            item_records = frappe.get_all(
                "Item",
                filters={"name": ["in", item_codes]},
                fields=["name", "item_name", "item_group", "brand", "stock_uom"],
            )
            item_details_map = {r.name: r for r in item_records}

        pricing_items = []
        index_map = []
        prepared_items = [frappe._dict(row) for row in items]

        for idx, item in enumerate(prepared_items):
            item_code = item.get("item_code")
            qty = flt(item.get("qty") or item.get("quantity") or 0)

            if not item_code or qty <= 0:
                continue

            # Use batch-fetched item details
            cached = item_details_map.get(item_code)

            conversion_factor = flt(item.get("conversion_factor") or 1) or 1
            price_list_rate = flt(item.get("price_list_rate") or item.get("rate") or 0)

            pricing_items.append(
                frappe._dict(
                    {
                        "doctype": "Sales Invoice Item",
                        "name": item.get("name") or f"POS-{idx}",
                        "item_code": item_code,
                        "item_name": (
                            cached.item_name if cached else item.get("item_name")
                        ),
                        "item_group": (
                            cached.item_group if cached else item.get("item_group")
                        ),
                        "brand": (cached.brand if cached else item.get("brand")),
                        "qty": qty,
                        "stock_qty": qty * conversion_factor,
                        "conversion_factor": conversion_factor,
                        "uom": item.get("uom")
                        or item.get("stock_uom")
                        or (cached.stock_uom if cached else None),
                        "stock_uom": item.get("stock_uom")
                        or (cached.stock_uom if cached else None),
                        "price_list_rate": price_list_rate,
                        "base_price_list_rate": price_list_rate,
                        "rate": flt(item.get("rate") or price_list_rate),
                        "base_rate": flt(item.get("rate") or price_list_rate),
                        "discount_percentage": 0,
                        "discount_amount": 0,
                        "warehouse": item.get("warehouse") or profile.warehouse,
                        "parenttype": invoice.get("doctype") or "Sales Invoice",
                    }
                )
            )
            index_map.append(idx)

            # Clear previously applied promotional metadata if the
            # current quantity can no longer satisfy the rule.
            item.discount_percentage = 0
            item.discount_amount = 0
            item.pricing_rules = []
            item.applied_promotional_schemes = []

        if not pricing_items:
            return {"items": items}

        company_currency = frappe.get_cached_value(
            "Company", profile.company, "default_currency"
        )

        # Get customer details if customer is provided
        customer = invoice.get("customer")
        customer_group = invoice.get("customer_group")
        territory = invoice.get("territory")

        if customer and not customer_group:
            # Fetch customer_group from customer
            try:
                customer_data = frappe.get_cached_value(
                    "Customer", customer, ["customer_group", "territory"], as_dict=1
                )
                if customer_data:
                    customer_group = customer_data.get("customer_group")
                    if not territory:
                        territory = customer_data.get("territory")
            except Exception as e:
                # Customer lookup failed, will use defaults
                frappe.log_error(
                    f"Failed to fetch customer data for {customer}: {e}",
                    "Customer Data Lookup"
                )

        # If still no customer_group, use default
        if not customer_group:
            from pos_next.api.customers import default_customer_group
            customer_group = default_customer_group()

        pricing_args = frappe._dict(
            {
                "doctype": invoice.get("doctype") or "Sales Invoice",
                "name": invoice.get("name") or "POS-INVOICE",
                "company": profile.company,
                "transaction_date": invoice.get("posting_date") or nowdate(),
                "posting_date": invoice.get("posting_date") or nowdate(),
                "posting_time": invoice.get("posting_time") or nowtime(),
                "currency": invoice.get("currency")
                or profile.get("currency")
                or company_currency,
                "conversion_rate": flt(invoice.get("conversion_rate") or 1) or 1,
                "plc_conversion_rate": flt(invoice.get("plc_conversion_rate") or 1)
                or 1,
                "price_list": invoice.get("price_list")
                or profile.get("selling_price_list"),
                "customer": customer,
                "customer_group": customer_group,
                "territory": territory,
                "items": pricing_items,
            }
        )

        from pos_next.pricing_rule_time_window import is_pricing_rule_in_time_window
        from pos_next.pricing_rule_warehouse import (
            filter_pricing_rule_names_by_warehouse,
            resolve_transaction_warehouse,
        )

        transaction_warehouse = resolve_transaction_warehouse(profile, items)

        if selected_offer_names:
            selected_offer_names = {
                name
                for name in selected_offer_names
                if is_pricing_rule_in_time_window(name, pricing_args)
            }
            selected_offer_names = set(
                filter_pricing_rule_names_by_warehouse(
                    selected_offer_names, transaction_warehouse
                )
            )

        # Call ERPNext pricing engine - it handles all conflicts based on priority
        #
        # Why we pass pricing_args twice:
        # - 1st param (args): ERPNext extracts and pops 'items' from this, then processes each item individually
        # - 2nd param (doc): Used by 'mixed_conditions' pricing rules to access the FULL items list
        #                    for quantity accumulation across different items in the same group
        #
        # Example: A rule "Buy 2 from Demo Item Group, get 10% off" with mixed_conditions=1
        # needs to see ALL items (1 Book + 1 Camera) to know total qty=2, not just each item's qty=1
        #
        # See: erpnext/accounts/doctype/pricing_rule/utils.py -> get_qty_and_rate_for_mixed_conditions()
        pricing_results = erpnext_apply_pricing_rule(pricing_args, doc=pricing_args) or []

        raw_rule_names = set()
        for result in pricing_results:
            if not result:
                continue
            rules = []
            if erpnext_get_applied_pricing_rules:
                rules = erpnext_get_applied_pricing_rules(result.get("pricing_rules"))
            else:
                raw_rules = result.get("pricing_rules") or []
                if isinstance(raw_rules, str):
                    if raw_rules.startswith("["):
                        rules = json.loads(raw_rules)
                    else:
                        rules = [r.strip() for r in raw_rules.split(",") if r.strip()]
                elif isinstance(raw_rules, (list, tuple, set)):
                    rules = list(raw_rules)
            raw_rule_names.update(rules)
            for free_item in result.get("free_item_data") or []:
                rule_name = free_item.get("pricing_rules")
                if rule_name:
                    raw_rule_names.add(rule_name)

        # Include explicitly selected offers so product-discount rules are in rule_map
        # even when ERPNext only returns them via free_item_data.
        candidate_rule_names = set(raw_rule_names)
        if selected_offer_names:
            candidate_rule_names.update(selected_offer_names)

        # Build a map of applicable pricing rules from the ERPNext engine results.
        #
        # ERPNext has two types of pricing rules:
        #
        # 1. Promotional Scheme Rules (promotional_scheme is set):
        #    - Created automatically when a Promotional Scheme is saved
        #    - The scheme acts as a "template" that generates one or more Pricing Rules
        #    - Example: "Summer Sale" scheme creates "PRLE-0001", "PRLE-0002" rules
        #
        # 2. Standalone Pricing Rules (promotional_scheme is empty):
        #    - Created directly as Pricing Rule documents
        #    - Not linked to any Promotional Scheme
        #    - Example: A direct "10% off Item X" rule created in Pricing Rule doctype
        #
        # We include BOTH types for POS, but exclude coupon_code_based rules
        # (those require explicit coupon entry and are handled separately).
        #
        rule_map = {}
        if candidate_rule_names:
            rule_records = frappe.get_all(
                "Pricing Rule",
                filters={"name": ["in", list(candidate_rule_names)]},
                fields=[
                    "name",
                    "promotional_scheme",
                    "coupon_code_based",
                    "promotional_scheme_id",
                    "price_or_product_discount",
                ],
            )
            for record in rule_records:
                # Skip coupon-based rules (require explicit coupon code entry)
                if record.coupon_code_based:
                    continue

                # Include both promotional scheme rules and standalone pricing rules
                rule_map[record.name] = record

        if selected_offer_names:
            # Restrict available rules to the ones explicitly selected from the UI.
            rule_map = {
                name: details
                for name, details in rule_map.items()
                if name in selected_offer_names
            }

        applied_rules = set()
        free_items = []

        if rule_map:
            for result, item_index in zip(pricing_results, index_map):
                if not result:
                    continue

                if erpnext_get_applied_pricing_rules:
                    rule_names = erpnext_get_applied_pricing_rules(
                        result.get("pricing_rules")
                    )
                else:
                    raw_rules = result.get("pricing_rules") or []
                    if isinstance(raw_rules, str):
                        if raw_rules.startswith("["):
                            rule_names = json.loads(raw_rules)
                        else:
                            rule_names = [
                                r.strip() for r in raw_rules.split(",") if r.strip()
                            ]
                    elif isinstance(raw_rules, (list, tuple, set)):
                        rule_names = list(raw_rules)
                    else:
                        rule_names = []

                applicable_rule_names = [
                    name for name in rule_names or [] if name in rule_map
                ]

                # Product-discount rules may only return free_item_data (no line discount).
                for free_item in result.get("free_item_data") or []:
                    rule_name = free_item.get("pricing_rules")
                    if not rule_name or rule_name not in rule_map:
                        continue
                    applied_rules.add(rule_name)
                    free_item_doc = frappe._dict(free_item)
                    free_item_doc.applied_promotional_scheme = rule_map[
                        rule_name
                    ].promotional_scheme
                    free_items.append(free_item_doc)

                if not applicable_rule_names:
                    continue

                applied_rules.update(applicable_rule_names)

                item_doc = prepared_items[item_index]
                qty = flt(item_doc.get("qty") or item_doc.get("quantity") or 0)
                price_list_rate = flt(
                    result.get("price_list_rate")
                    or item_doc.get("price_list_rate")
                    or item_doc.get("rate")
                    or 0
                )

                # Get discount from result or fetch from pricing rule
                discount_percentage = flt(result.get("discount_percentage") or 0)
                per_unit_discount = flt(result.get("discount_amount") or 0)

                # Quy tắc loại "Rate" ẤN ĐỊNH giá bán chứ không giảm giá (PM-TASK-00125).
                # ERPNext chỉ trả về `price_list_rate` mới kèm `pricing_rule_for = "Rate"`,
                # KHÔNG có discount_percentage/discount_amount nào — nên nếu vẫn giữ `rate`
                # cũ trong giỏ thì tổng tiền không đổi, POS báo "Applied" mà giá y nguyên.
                # Trên desk không lộ vì form JS tự tính lại rate từ price_list_rate.
                an_dinh_gia = cstr(result.get("pricing_rule_for")) == "Rate"

                # If ERPNext didn't calculate discount (validate_applied_rule=1),
                # we need to fetch and apply it manually
                if (
                    not discount_percentage
                    and not per_unit_discount
                    and applicable_rule_names
                ):
                    for rule_name in applicable_rule_names:
                        rule_doc = rule_map.get(rule_name)
                        if not rule_doc:
                            continue

                        # Fetch full pricing rule to get discount values
                        full_rule = frappe.get_cached_doc("Pricing Rule", rule_name)

                        if not is_pricing_rule_in_time_window(
                            full_rule, pricing_args
                        ):
                            continue

                        if (
                            full_rule.rate_or_discount == "Discount Percentage"
                            and full_rule.discount_percentage
                        ):
                            discount_percentage += flt(full_rule.discount_percentage)
                        elif (
                            full_rule.rate_or_discount == "Discount Amount"
                            and full_rule.discount_amount
                        ):
                            per_unit_discount += flt(full_rule.discount_amount)
                        elif full_rule.rate_or_discount == "Rate" and full_rule.rate:
                            # Apply fixed rate
                            price_list_rate = flt(full_rule.rate)
                            an_dinh_gia = True

                line_discount_amount = 0
                if discount_percentage and qty and price_list_rate:
                    line_discount_amount = (
                        price_list_rate * qty * discount_percentage / 100
                    )
                elif per_unit_discount and qty:
                    line_discount_amount = per_unit_discount * qty
                else:
                    line_discount_amount = per_unit_discount

                if (
                    not discount_percentage
                    and line_discount_amount
                    and qty
                    and price_list_rate
                ):
                    base_amount = price_list_rate * qty
                    if base_amount:
                        discount_percentage = (line_discount_amount / base_amount) * 100

                item_doc.discount_percentage = discount_percentage
                item_doc.discount_amount = line_discount_amount
                item_doc.price_list_rate = price_list_rate
                if an_dinh_gia:
                    # Giá chương trình ĐÈ lên giá thu ngân vừa gõ — khách chốt 22/08,
                    # giống hệt cách màn Hoá đơn bán hàng đang chạy.
                    gia_ap_dung = price_list_rate
                    if discount_percentage:
                        gia_ap_dung = gia_ap_dung * (1 - discount_percentage / 100.0)
                    elif per_unit_discount:
                        gia_ap_dung = gia_ap_dung - per_unit_discount
                    item_doc.rate = flt(gia_ap_dung)
                else:
                    item_doc.rate = flt(item_doc.get("rate") or price_list_rate)
                # ERPNext expects pricing_rules as comma-separated string, not a list
                item_doc.pricing_rules = (
                    ",".join(applicable_rule_names) if applicable_rule_names else ""
                )

                item_doc.applied_promotional_schemes = list(
                    {
                        rule_map[name].promotional_scheme
                        for name in applicable_rule_names
                        if rule_map[name].promotional_scheme
                    }
                )

        # Enrich lines with item master data for group/brand rule matching
        for item in prepared_items:
            cached = item_details_map.get(item.get("item_code"))
            if cached:
                if not item.get("item_group"):
                    item.item_group = cached.item_group
                if not item.get("brand"):
                    item.brand = cached.brand

        transaction_result = _apply_transaction_pricing_rules(
            pricing_args,
            prepared_items,
            profile,
            invoice,
            selected_offer_names,
        )

        transaction_result = _supplement_additional_discount_for_unapplied(
            pricing_args,
            prepared_items,
            profile,
            invoice,
            selected_offer_names,
            applied_rules,
            transaction_result,
        )

        if transaction_result.get("transaction_pricing_rule"):
            applied_rules.add(transaction_result.transaction_pricing_rule)

        preview_totals = _preview_cart_totals(
            pricing_args,
            prepared_items,
            profile,
            invoice,
            transaction_result,
        )

        free_items = _deduplicate_free_item_rows(free_items)

        return _build_apply_offers_response(
            prepared_items,
            free_items,
            applied_rules,
            transaction_result,
            preview_totals,
        )
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Apply Offers Error")
        frappe.throw(_("Error applying offers: {0}").format(str(e)))
