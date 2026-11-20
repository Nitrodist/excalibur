import csv
import email
from email.message import EmailMessage
from io import BytesIO, StringIO
from pathlib import Path

import pytest

from excalibur.invoices import InvoiceParseError
from excalibur.payables import parse_payable_text, parse_payment_email
from excalibur.www.app import create_app
from excalibur import configuration as conf

_ROOT = Path(__file__).resolve().parents[1]
AIR_WISE = _ROOT / "Invoice from Air Wise Inc..eml"
QUIK_SAND = _ROOT / "Invoice 94527 from AULD'S LTD_QUIK-SAND.eml"


@pytest.fixture
def client():
    application = create_app(conf)
    application.config["TESTING"] = True
    return application.test_client()


def _pdf_from(path):
    message = email.message_from_bytes(path.read_bytes())
    for part in message.walk():
        filename = part.get_filename()
        if filename and filename.lower().endswith(".pdf"):
            return filename, part.get_payload(decode=True)
    raise AssertionError(f"{path.name} has no PDF attachment")


def _eml(pdf, filename, subject, body):
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = "Billing <billing@example.com>"
    message["To"] = "rcfoodsmcd@gmail.com"
    message.set_content(body)
    message.add_attachment(
        pdf, maintype="application", subtype="pdf", filename=filename
    )
    return message.as_bytes()


@pytest.mark.skipif(not AIR_WISE.is_file(), reason="Air Wise sample email is missing")
def test_air_wise_invoice_comes_from_the_attached_pdf():
    parsed = parse_payment_email(AIR_WISE.read_bytes(), AIR_WISE.name)
    assert parsed["failures"] == []
    record = parsed["records"][0]
    assert record["attachment"] == "RCFoodsLtd_Invoice_34521_BVB.pdf"
    assert record["supplier"] == "Air Wise Inc."
    assert record["invoice_number"] == "34521"
    assert record["invoice_date"] == "10/01/2026"
    assert record["amount_due_date"] == "10/01/2026"
    assert record["store_code"] == "GP"
    assert record["location"] == "Grant Park"
    assert record["total_order"] == "343.94"
    assert record["warnings"] == []
    line = record["accounts"]["1"]
    assert line["description"] == "Contract Maintanance"
    assert line["net"] == "307.09"
    assert line["tax"] == "36.85"
    assert line["tax_code"] == "GST/PST MB"
    assert "TicketId" not in record["supplier"]


@pytest.mark.skipif(not AIR_WISE.is_file(), reason="Air Wise sample email is missing")
def test_email_body_does_not_replace_the_attached_invoice():
    filename, pdf = _pdf_from(AIR_WISE)
    data = _eml(
        pdf,
        filename,
        "Invoice from Someone Else",
        "Invoice #1\nTotal $1.00\nPlease pay Someone Else immediately.",
    )
    record = parse_payment_email(data, "rewritten.eml")["records"][0]
    assert record["supplier"] == "Air Wise Inc."
    assert record["invoice_number"] == "34521"
    assert record["total_order"] == "343.94"
    assert record["accounts"]["1"]["net"] == "307.09"


@pytest.mark.skipif(not QUIK_SAND.is_file(), reason="Quik-Sand sample email is missing")
def test_quik_sand_invoice_comes_from_the_attached_pdf():
    parsed = parse_payment_email(QUIK_SAND.read_bytes(), QUIK_SAND.name)
    assert parsed["failures"] == []
    record = parsed["records"][0]
    assert record["attachment"] == "quik-sand email invoice_94527.pdf"
    assert record["supplier"] == "AULD'S LTD/QUIK-SAND"
    assert record["invoice_number"] == "94527"
    assert record["invoice_date"] == "11/01/2026"
    assert record["amount_due_date"] == "12/01/2026"
    assert record["store_code"] == "PS"
    assert record["location"] == "Pembina"
    assert record["total_order"] == "931.84"
    assert record["warnings"] == []
    line = record["accounts"]["1"]
    assert line["net"] == "832.00"
    assert line["tax"] == "99.84"
    assert line["tax_code"] == "GST/PST MB"
    assert "QUIK-MELT PRO" in line["description"]
    assert "market split" not in line["description"].lower()


def test_two_lines_share_invoice_tax_and_still_match_the_total():
    text = """
    www.airwiseinc.ca
    Invoice #100
    Date: Thu Oct 1, 2026
    Item(s)
    1 Widget A $100.00 $100.00
    2 Widget B $50.00 $50.00
    Subtotal $150.00
    [(Taxes) - PST: $10.50]
    [(Taxes) - GST: $7.50]
    Total $168.00
    Due on receipt
    """
    record = parse_payable_text(text)
    assert record["supplier"] == "Air Wise Inc."
    assert record["total_order"] == "168.00"
    assert record["warnings"] == []
    assert record["accounts"]["1"]["net"] == "100.00"
    assert record["accounts"]["1"]["tax"] == "12.00"
    assert record["accounts"]["2"]["net"] == "50.00"
    assert record["accounts"]["2"]["tax"] == "6.00"


def test_one_cent_tax_rounding_follows_the_invoice_total():
    text = """
    www.airwiseinc.ca
    Invoice #34523
    Date: Thu Oct 1, 2026
    1725 Kenaston Blvd
    Item(s)
    1 Contract Maintanance $366.70 $366.70
    Subtotal $366.70
    [(Taxes) - PST: $25.67]
    [(Taxes) - GST: $18.34]
    Total $410.70
    Due on receipt
    """
    record = parse_payable_text(text)
    assert record["warnings"] == []
    assert record["store_code"] == "KEN"
    assert record["accounts"]["1"]["tax"] == "44.00"
    assert record["total_order"] == "410.70"


def test_email_without_a_pdf_is_rejected():
    message = EmailMessage()
    message["Subject"] = "Invoice from Air Wise Inc."
    message.set_content("Please find your invoice attached.")
    with pytest.raises(InvoiceParseError, match="No invoice PDF"):
        parse_payment_email(message.as_bytes(), "note.eml")


@pytest.mark.skipif(
    not AIR_WISE.is_file() or not QUIK_SAND.is_file(),
    reason="sample payment emails are missing",
)
def test_payables_page_previews_each_email_and_downloads_csv(client):
    uploads = [
        (BytesIO(AIR_WISE.read_bytes()), AIR_WISE.name),
        (BytesIO(QUIK_SAND.read_bytes()), QUIK_SAND.name),
    ]
    page = client.post(
        "/payables",
        data={"files": uploads},
        content_type="multipart/form-data",
    )
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "2 files" in body
    assert AIR_WISE.name in body
    assert "QUIK-SAND.eml" in body
    assert "RCFoodsLtd_Invoice_34521_BVB.pdf" in body
    assert "Air Wise Inc." in body
    assert "AULD&#39;S LTD/QUIK-SAND" in body or "AULD'S LTD/QUIK-SAND" in body
    assert "34521" in body
    assert "94527" in body
    assert "Contract Maintanance" in body
    assert "QUIK-MELT PRO" in body
    assert "307.09" in body
    assert "832.00" in body
    assert "GST/PST MB" in body
    assert "Grant Park" in body
    assert "Pembina" in body
    assert "Total − lines 0.00" in body
    assert "Download CSV" in body
    assert "pls market split" not in body
    assert "TicketId" not in body
    assert "Supplier,Bill Date,Due Date,Account" in body

    downloaded = client.post(
        "/payables?format=csv",
        data={
            "files": [
                (BytesIO(AIR_WISE.read_bytes()), AIR_WISE.name),
                (BytesIO(QUIK_SAND.read_bytes()), QUIK_SAND.name),
            ]
        },
        content_type="multipart/form-data",
    )
    assert downloaded.status_code == 200
    assert "text/csv" in downloaded.content_type
    rows = list(csv.DictReader(StringIO(downloaded.get_data(as_text=True))))
    assert len(rows) == 2
    by_bill = {row["Bill No"]: row for row in rows}
    air = by_bill["34521"]
    sand = by_bill["94527"]
    assert air["Supplier"] == "Air Wise Inc."
    assert air["Bill Date"] == "10/01/2026"
    assert air["Due Date"] == "10/01/2026"
    assert air["Account"] == "Contract Maintanance"
    assert air["Line Description"] == "Contract Maintanance"
    assert air["Line Amount"] == "307.09"
    assert air["Line Tax Code"] == "GST/PST MB"
    assert air["Line Tax Amount"] == "36.85"
    assert sand["Supplier"] == "AULD'S LTD/QUIK-SAND"
    assert sand["Bill Date"] == "11/01/2026"
    assert sand["Due Date"] == "12/01/2026"
    assert sand["Line Amount"] == "832.00"
    assert sand["Line Tax Amount"] == "99.84"
    assert sand["Line Tax Code"] == "GST/PST MB"
    assert "QUIK-MELT PRO" in sand["Line Description"]
    assert "Filename" not in rows[0]


def test_payables_page_accepts_one_email(client):
    if not AIR_WISE.is_file():
        pytest.skip("Air Wise sample email is missing")
    page = client.post(
        "/payables",
        data={"files": (BytesIO(AIR_WISE.read_bytes()), AIR_WISE.name)},
        content_type="multipart/form-data",
    )
    assert page.status_code == 200
    assert b"1 file" in page.data
    assert b"34521" in page.data


def test_payables_page_is_separate_from_bulk(client):
    page = client.get("/payables")
    assert page.status_code == 200
    assert b"Upload supplier emails or invoice PDFs" in page.data
    assert b'name="files"' in page.data
    assert b"multiple" in page.data
    assert b"Upload or drop emails or PDFs" in page.data
    assert b".pdf" in page.data
    bulk = client.get("/bulk")
    assert b"Upload or drop emails or PDFs" not in bulk.data


def test_payables_keeps_a_good_email_when_another_file_fails(client):
    if not AIR_WISE.is_file():
        pytest.skip("Air Wise sample email is missing")
    message = EmailMessage()
    message["Subject"] = "No attachment"
    message.set_content("Please pay this from the email body. Total $9.00")
    page = client.post(
        "/payables",
        data={
            "files": [
                (BytesIO(AIR_WISE.read_bytes()), AIR_WISE.name),
                (BytesIO(message.as_bytes()), "empty.eml"),
            ]
        },
        content_type="multipart/form-data",
    )
    body = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "34521" in body
    assert "empty.eml" in body
    assert "No invoice PDF" in body
    assert "left out of the CSV" in body
    assert "$9.00" not in body


def test_payables_accepts_a_pdf_invoice(client):
    if not AIR_WISE.is_file():
        pytest.skip("Air Wise sample email is missing")
    filename, pdf = _pdf_from(AIR_WISE)
    page = client.post(
        "/payables",
        data={"files": (BytesIO(pdf), filename)},
        content_type="multipart/form-data",
    )
    body = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "1 file" in body
    assert filename in body
    assert "34521" in body
    assert "307.09" in body
    assert "Air Wise Inc." in body


def test_payables_accepts_a_mix_of_emails_and_pdfs(client):
    if not AIR_WISE.is_file() or not QUIK_SAND.is_file():
        pytest.skip("sample payment emails are missing")
    filename, pdf = _pdf_from(AIR_WISE)
    page = client.post(
        "/payables",
        data={
            "files": [
                (BytesIO(QUIK_SAND.read_bytes()), QUIK_SAND.name),
                (BytesIO(pdf), filename),
            ]
        },
        content_type="multipart/form-data",
    )
    body = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "2 files" in body
    assert "94527" in body
    assert "34521" in body
    assert "QUIK-MELT PRO" in body
    assert "Contract Maintanance" in body
    downloaded = client.post(
        "/payables?format=csv",
        data={
            "files": [
                (BytesIO(QUIK_SAND.read_bytes()), QUIK_SAND.name),
                (BytesIO(pdf), filename),
            ]
        },
        content_type="multipart/form-data",
    )
    rows = list(csv.DictReader(StringIO(downloaded.get_data(as_text=True))))
    assert {row["Bill No"] for row in rows} == {"94527", "34521"}


def test_payables_rejects_a_file_that_is_neither_email_nor_pdf(client):
    response = client.post(
        "/payables",
        data={"files": (BytesIO(b"hello"), "notes.txt")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 422
    assert b"email (.eml) or a PDF" in response.data
