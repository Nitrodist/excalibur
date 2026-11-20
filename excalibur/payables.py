"""Read supplier payment emails and the invoice PDF attached to each one.

Gmail ".eml" files often include a short note plus a PDF. The bill fields
come from that PDF. The email body is not an invoice. Martin Brower
statements still use the G/L map. Other suppliers become one QuickBooks
line per invoice line, with GST and PST carried on those lines.
"""

import email
import os
import re
import tempfile
from decimal import Decimal
from email import policy

from .invoices import (
    InvoiceParseError,
    _display_money,
    _quickbooks_rows,
    _reconciliation_warning,
    display_verification,
    format_money,
    layout_text,
    parse_invoice_text,
    parse_money,
)

# Text that appears on the invoice PDF, not in the email, identifies the vendor.
_VENDORS = (
    ("Air Wise Inc.", ("airwiseinc.ca", "891204612")),
    ("AULD'S LTD/QUIK-SAND", ("100339142", "quik-melt")),
)

# Service address printed on the invoice -> store, as used on filed copies.
# The head office on Bairdmore is the bill-to address, so it is not a store.
_LOCATIONS = (
    ("425 nathaniel", "GP", "1187", "Grant Park"),
    ("grant park", "GP", "1187", "Grant Park"),
    ("1725 kenaston", "KEN", "26060", "Kenaston"),
    ("664 portage", "SHER", "26056", "Sherbrook"),
    ("3045 pembina", "PS", "7094", "Pembina"),
    ("pembina hwy", "PS", "7094", "Pembina"),
    ("457 sterling", "SEA", "40700", "Seasons"),
    ("seasons of tuxedo", "SEA", "40700", "Seasons"),
)

_PROVINCE_NAMES = (
    ("MANITOBA", "MB"),
    ("SASKATCHEWAN", "SK"),
    ("ONTARIO", "ON"),
    ("ALBERTA", "AB"),
    ("BRITISH COLUMBIA", "BC"),
    ("QUEBEC", "QC"),
)
_MONTHS = {}
for _index, _name in enumerate(
    (
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ),
    start=1,
):
    _MONTHS[_name] = _index
    _MONTHS[_name.lower()] = _index
    _MONTHS[_name[:3]] = _index
    _MONTHS[_name[:3].lower()] = _index

_CASH = r"\$?\s*-?(?:\d[\d,]*\.\d{2}|\.\d{2})-?"
_CASH_RE = re.compile(_CASH)
_LONG_DATE = re.compile(
    r"\b(?P<month>January|February|March|April|May|June|July|August|"
    r"September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|"
    r"Sep|Oct|Nov|Dec)\s+(?P<day>\d{1,2}),?\s+(?P<year>\d{4})",
    re.I,
)
_NUMERIC_DATE = re.compile(r"\b(\d{1,2}/\d{1,2}/\d{2,4})\b")
_FORWARD = re.compile(r"^(?:(?:re|fw|fwd)\s*:\s*)+", re.I)


def parse_payment_upload(data, filename):
    """Read one uploaded email or a PDF invoice.

    An email is read from its PDF attachment. A PDF is the invoice itself.
    """
    lower = (filename or "").lower()
    if lower.endswith(".pdf"):
        if len(data) > 20 * 1024 * 1024:
            raise InvoiceParseError("PDF is larger than 20 MB.")
        record = parse_payable_pdf_bytes(data)
        record["email_filename"] = filename
        record["attachment"] = filename
        return {"records": [record], "failures": []}
    if lower.endswith(".eml"):
        if len(data) > 30 * 1024 * 1024:
            raise InvoiceParseError("Email is larger than 30 MB.")
        return parse_payment_email(data, filename)
    raise InvoiceParseError("Upload an email (.eml) or a PDF invoice.")


def parse_payment_email(data, filename="email.eml"):
    """Return invoice records read from PDF attachments, plus attachment errors.

    Raises InvoiceParseError when the message has no invoice PDF at all.
    A PDF that cannot be read is reported in ``failures`` so the other
    attachments on the same email can still be exported.
    """
    if not data or not data.strip():
        raise InvoiceParseError("Email is empty.")
    message = email.message_from_bytes(data, policy=policy.default)
    hint = email_supplier_hint(message)
    attachments = _pdf_attachments(message)
    if not attachments:
        raise InvoiceParseError("No invoice PDF attached.")

    records = []
    failures = []
    for attachment_name, payload in attachments:
        if len(payload) > 20 * 1024 * 1024:
            failures.append(
                {
                    "attachment": attachment_name,
                    "error": "PDF is larger than 20 MB.",
                }
            )
            continue
        try:
            record = parse_payable_pdf_bytes(payload, hint=hint)
        except InvoiceParseError as exc:
            failures.append({"attachment": attachment_name, "error": str(exc)})
            continue
        record["email_filename"] = filename
        record["attachment"] = attachment_name
        records.append(record)
    return {"records": records, "failures": failures}


def parse_payable_pdf_bytes(data, hint=None):
    """Parse one invoice PDF. Martin Brower files keep their G/L mapping."""
    if not data.startswith(b"%PDF"):
        raise InvoiceParseError("Attachment is not a PDF.")
    fd, name = tempfile.mkstemp(suffix=".pdf")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        try:
            text = layout_text(name)
        except Exception as exc:
            raise InvoiceParseError(f"Could not read PDF: {exc}") from exc
    finally:
        os.unlink(name)
    text = _normalize(text)
    if "G/L Acct" in text or ("Amount Due" in text and "Invoice" in text):
        try:
            return parse_invoice_text(text)
        except InvoiceParseError:
            pass
    return parse_payable_text(text, hint=hint)


def parse_payable_text(text, hint=None):
    """Parse a non-Martin-Brower invoice from layout text."""
    text = _normalize(text)
    if _is_mhelpdesk(text):
        return _parse_mhelpdesk(text, hint)
    if _is_itemized(text):
        return _parse_itemized(text, hint)
    raise InvoiceParseError(
        "This PDF does not look like a supplier invoice. "
        "No invoice number, date, and total were found."
    )


def email_supplier_hint(message):
    """Vendor name from the subject, used only when the PDF does not name one."""
    subject = _FORWARD.sub("", message.get("subject") or "").strip()
    match = re.search(r"\bfrom\s+(.+)$", subject, re.I)
    if match:
        return _clean_name(match.group(1))
    name, address = email.utils.parseaddr(message.get("from") or "")
    lowered = f"{name} {address}".lower()
    if name and "mcdonald" not in lowered and "rc foods" not in lowered:
        return _clean_name(name)
    return None


def preview_invoice(record):
    """The QuickBooks lines for one invoice, formatted for the results table."""
    lines = []
    for row in _quickbooks_rows(record):
        lines.append(
            {
                "account": row[3],
                "description": row[4],
                "amount": _display_money(row[5]),
                "tax_code": row[6],
                "tax": _display_money(row[7]),
            }
        )
    return {
        "attachment": record.get("attachment") or "",
        "supplier": record.get("supplier") or "",
        "invoice_number": record.get("invoice_number") or "",
        "invoice_date": record.get("invoice_date") or "",
        "amount_due_date": record.get("amount_due_date") or "",
        "store_code": record.get("store_code"),
        "location": record.get("location"),
        "total_order": _display_money(record["total_order"]),
        "lines": lines,
        "verification": display_verification(record),
        "warnings": list(record.get("warnings") or []),
    }


def _pdf_attachments(message):
    found = []
    seen = set()
    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        content_type = part.get_content_type()
        is_pdf = content_type in ("application/pdf", "application/x-pdf") or (
            filename and filename.lower().endswith(".pdf")
        )
        if not is_pdf:
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        digest = hash(payload)
        if digest in seen:
            continue
        seen.add(digest)
        found.append((filename or "invoice.pdf", payload))
    return found


def _is_mhelpdesk(text):
    lowered = text.lower()
    return "mhelpdesk" in lowered or "[(taxes)" in lowered


def _is_itemized(text):
    lowered = text.lower()
    has_total = "subtotal" in lowered or "total amount" in lowered
    has_invoice = "invoice no" in lowered or "invoice #" in lowered
    return has_total and has_invoice


def _parse_mhelpdesk(text, hint):
    invoice_number = _search(r"Invoice\s*#\s*:?\s*(\d+)", text)
    invoice_date = _labeled_date(text, (r"(?<!Due )Date:\s*([^\n]+)",))
    due = _due_date(text, invoice_date)
    lines = _lines_in_section(
        text,
        ("Item(s)",),
        ("Subtotal",),
        with_unit=False,
    )
    taxes = _bracket_taxes(text)
    total = _search_money(rf"^\s*Total\s+({_CASH})\s*$", text)
    return _finish(
        text,
        hint,
        invoice_number,
        invoice_date,
        due,
        lines,
        taxes,
        total,
        missing_total="Total",
    )


def _parse_itemized(text, hint):
    invoice_number = _search(r"Invoice\s+No\.?\s*:?\s*([A-Za-z0-9-]+)", text)
    if invoice_number and invoice_number.endswith("."):
        invoice_number = invoice_number[:-1]
    invoice_date = _labeled_date(
        text,
        (r"Invoice Date:\s*([^\n]+)", r"(?<!Due )Date:\s*([^\n]+)"),
    )
    due = _due_date(text, invoice_date)
    lines = _lines_in_section(
        text,
        ("Unit Price", "Description"),
        ("Subtotal",),
        with_unit=True,
    )
    taxes = _plain_taxes(text)
    total = _search_money(rf"Total Amount\s*\$?\s*({_CASH})", text)
    if total is None:
        total = _search_money(rf"^\s*Total\s+({_CASH})\s*$", text)
    return _finish(
        text,
        hint,
        invoice_number,
        invoice_date,
        due,
        lines,
        taxes,
        total,
        missing_total="Total Amount",
    )


def _finish(
    text,
    hint,
    invoice_number,
    invoice_date,
    due,
    lines,
    taxes,
    total,
    missing_total,
):
    missing = []
    if not invoice_number:
        missing.append("invoice number")
    if not invoice_date:
        missing.append("invoice date")
    if total is None:
        missing.append(missing_total)
    if not lines:
        missing.append("line items")
    if missing:
        raise InvoiceParseError(
            "This PDF does not look like a supplier invoice. Missing "
            + ", ".join(missing)
            + "."
        )

    supplier, unknown = _supplier(text, hint)
    province = _province(text)
    gst = taxes.get("GST", Decimal("0.00"))
    pst = taxes.get("PST", Decimal("0.00"))
    hst = taxes.get("HST", Decimal("0.00"))
    gst, pst, hst = _penny_adjust(
        gst, pst, hst, [net for _description, net in lines], total
    )
    tax_code = _tax_code(gst, pst, hst, province)
    combined = (gst + pst + hst).quantize(Decimal("0.01"))
    shares = _allocate([net for _description, net in lines], combined)
    accounts = {}
    for index, ((description, net), share) in enumerate(zip(lines, shares), start=1):
        accounts[str(index)] = {
            "description": description,
            "net": format_money(net),
            "tax": format_money(share),
            "account_name": description,
            "line_description": description,
            "tax_code": tax_code,
        }
    location = _location(text)
    warnings = []
    if unknown:
        warnings.append("Supplier name was not printed on the invoice.")
    record = {
        "invoice_number": invoice_number,
        "supplier": supplier,
        "store_number": location["store_number"],
        "store_code": location["store_code"],
        "location": location["location"],
        "invoice_date": _format_date(invoice_date),
        "pst": format_money(pst),
        "pst_province": province if pst else None,
        "gst_hst_tps": format_money(gst + hst),
        "amount_due_date": _format_date(due or invoice_date),
        "accounts": accounts,
        "total_order": format_money(total),
        "warnings": warnings,
    }
    warning = _reconciliation_warning(record)
    if warning:
        record["warnings"].append(warning)
    return record


def _lines_in_section(text, starts, ends, with_unit):
    section = _section(text, starts, ends)
    merged = []
    for raw in section.splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        if re.match(r"^\d+\s+\S+", line) or not merged:
            merged.append(line)
        else:
            merged[-1] = f"{merged[-1]} {line}"
    lines = []
    for line in merged:
        parsed = _line_from_text(line, with_unit=with_unit)
        if parsed:
            lines.append(parsed)
    return lines


def _line_from_text(line, with_unit):
    monies = list(_CASH_RE.finditer(line))
    if not monies:
        return None
    amount = _cash(monies[-1].group(0))
    price_at = -2 if len(monies) >= 2 else -1
    before = line[: monies[price_at].start()].strip()
    after = line[monies[-1].end() :].strip()
    match = re.match(r"^(?P<qty>\d+(?:\.\d+)?)\s+(?P<rest>.+)$", before)
    if not match:
        return None
    rest = match.group("rest").strip()
    qty = _trim_qty(match.group("qty"))
    if with_unit:
        unit_match = re.match(r"^(?P<unit>\S+)\s+(?P<desc>.+)$", rest)
        if not unit_match:
            return None
        description = re.sub(r"\s+[A-Z]\d{1,2}$", "", unit_match.group("desc").strip())
        if after:
            description = f"{description} {after}"
        description = " ".join(description.split())
        label = " ".join((qty, unit_match.group("unit"), description))
    else:
        label = " ".join(rest.split())
    label = label.strip(" -")
    if not label:
        return None
    return label, amount


def _bracket_taxes(text):
    found = {}
    for match in re.finditer(
        rf"\[\(Taxes\)\s*-\s*(GST|PST|HST)\s*:\s*({_CASH})\]",
        text,
        re.I,
    ):
        found[match.group(1).upper()] = _cash(match.group(2))
    return found


def _plain_taxes(text):
    """GST/PST/HST amount lines under the subtotal, not rate notes like 'GST 5%'."""
    found = {}
    for match in re.finditer(
        rf"^\s*(GST|PST|HST)\s+({_CASH})\s*$", text, re.I | re.M
    ):
        found[match.group(1).upper()] = _cash(match.group(2))
    return found


def _supplier(text, hint):
    lowered = text.lower()
    for name, needles in _VENDORS:
        if any(needle in lowered for needle in needles):
            return name, False
    if hint:
        return hint, False
    return "Unknown supplier", True


def _location(text):
    lowered = text.lower()
    focus = lowered
    for label in ("service location", "ship to:", "ship to"):
        index = lowered.rfind(label)
        if index != -1:
            focus = lowered[index : index + 500]
            break
    empty = {"store_code": None, "store_number": None, "location": None}
    for haystack in (focus, lowered):
        for needle, code, number, label in _LOCATIONS:
            if needle in haystack:
                return {
                    "store_code": code,
                    "store_number": number,
                    "location": label,
                }
    return empty


def _province(text):
    upper = text.upper()
    for name, code in _PROVINCE_NAMES:
        if name in upper:
            return code
    postal = re.search(
        r",\s*(MB|SK|ON|AB|BC|QC)\b|\b(MB|SK|ON|AB|BC|QC)\s+[A-Z]\d[A-Z]",
        upper,
    )
    if postal:
        return postal.group(1) or postal.group(2)
    if "WINNIPEG" in upper:
        return "MB"
    return None


def _tax_code(gst, pst, hst, province):
    if hst and not gst and not pst:
        return f"HST {province}" if province else "HST"
    if gst and pst:
        return f"GST/PST {province}" if province else "GST/PST"
    if gst:
        return "GST"
    if pst:
        return f"PST {province}" if province else "PST"
    return "Out of Scope"


def _penny_adjust(gst, pst, hst, nets, total):
    """Keep a one-cent tax-rounding difference from breaking the bill total.

    Some invoices print GST and PST that sum to a cent more or less than
    Total minus the line amounts. The exported line uses the total.
    """
    components = (gst + pst + hst).quantize(Decimal("0.01"))
    from_total = (total - sum(nets, Decimal("0.00"))).quantize(Decimal("0.01"))
    gap = (from_total - components).quantize(Decimal("0.01"))
    if gap == 0 or abs(gap) > Decimal("0.01"):
        return gst, pst, hst
    if pst:
        pst = (pst + gap).quantize(Decimal("0.01"))
    elif gst:
        gst = (gst + gap).quantize(Decimal("0.01"))
    elif hst:
        hst = (hst + gap).quantize(Decimal("0.01"))
    return gst, pst, hst


def _allocate(nets, tax):
    if not nets:
        return []
    tax = tax.quantize(Decimal("0.01"))
    if tax == 0 or len(nets) == 1:
        if len(nets) == 1:
            return [tax]
        return [Decimal("0.00")] * len(nets)
    total = sum(nets, Decimal("0.00"))
    if total == 0:
        return [Decimal("0.00")] * (len(nets) - 1) + [tax]
    shares = []
    remaining = tax
    for index, net in enumerate(nets):
        if index == len(nets) - 1:
            shares.append(remaining.quantize(Decimal("0.01")))
        else:
            share = (tax * net / total).quantize(Decimal("0.01"))
            shares.append(share)
            remaining -= share
    return shares


def _section(text, starts, ends):
    lowered = text.lower()
    start = None
    for marker in starts:
        index = lowered.find(marker.lower())
        if index != -1:
            start = index + len(marker)
            break
    if start is None:
        return ""
    rest = text[start:]
    cut = len(rest)
    lowered_rest = rest.lower()
    for marker in ends:
        index = lowered_rest.find(marker.lower())
        if index != -1:
            cut = min(cut, index)
    return rest[:cut]


def _due_date(text, invoice_date):
    match = re.search(r"\bDue(?:\s+Date)?\s*:?\s*([^\n]+)", text, re.I)
    if match:
        found = _parse_date(match.group(1))
        if found:
            return found
        if re.search(r"receipt", match.group(1), re.I):
            return invoice_date
    if re.search(r"due on receipt", text, re.I):
        return invoice_date
    return invoice_date


def _labeled_date(text, patterns):
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if not match:
            continue
        found = _parse_date(match.group(1))
        if found:
            return found
    return _parse_date(text)


def _parse_date(raw):
    if not raw:
        return None
    match = _LONG_DATE.search(raw)
    if match:
        month = _MONTHS.get(match.group("month").lower())
        if month:
            day = int(match.group("day"))
            year = int(match.group("year"))
            try:
                return (year, month, day)
            except ValueError:
                return None
    match = _NUMERIC_DATE.search(raw)
    if not match:
        return None
    pieces = match.group(1).split("/")
    month, day, year = (int(piece) for piece in pieces)
    if year < 100:
        year += 2000
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return (year, month, day)


def _format_date(parts):
    year, month, day = parts
    return f"{month:02d}/{day:02d}/{year}"


def _search(pattern, text):
    match = re.search(pattern, text, re.I)
    if not match:
        return None
    return match.group(1).strip()


def _search_money(pattern, text):
    match = re.search(pattern, text, re.I | re.M)
    if not match:
        return None
    return _cash(match.group(1))


def _cash(raw):
    cleaned = raw.replace("$", "").replace(" ", "")
    return parse_money(cleaned)


def _trim_qty(raw):
    if "." in raw:
        return raw.rstrip("0").rstrip(".")
    return raw


def _clean_name(raw):
    return " ".join(raw.replace("_", " ").split()).strip(" -")


def _normalize(text):
    return (
        text.replace("\u00a0", " ")
        .replace("\u202f", " ")
        .replace("\u2009", " ")
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
