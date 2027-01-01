"""Documents from outside the Gulf: currencies, number styles, tax rates, units and BoQ standards."""

from __future__ import annotations

from decimal import Decimal

import pytest

from src import regions
from src.extractors import deterministic as det
from src.extractors.pipeline import validate_lenient
from src.schemas import resolve_schema
from tests.fixtures.samples import Canvas


# ---------------------------------------------------------------------------
# Numbers and currencies
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "decimal_comma", "expected"),
    [
        ("1,23,456", False, "123456"),            # Indian lakh grouping
        ("12,34,567.89", False, "1234567.89"),
        ("1,00,00,000", False, "10000000"),       # one crore
        ("1 234,56", True, "1234.56"),            # French / Scandinavian
        ("1 234 567,8", True, "1234567.8"),
        ("1.234.567,89", True, "1234567.89"),     # German / Italian / Spanish
        ("CHF 1'234.50", False, "1234.50"),       # Swiss
        ("Rs. 4,500", False, "4500"),
        ("RM 1,250.00", False, "1250.00"),
        ("A$1,200.50", False, "1200.50"),
        ("R 1 234.56", False, "1234.56"),         # South Africa
        ("€ 1.234,56", True, "1234.56"),
        ("¥12,000", False, "12000"),
        ("12,500 MAD", False, "12500"),
        ("(SEK 3 400,00)", True, "-3400.00"),
    ],
)
def test_world_number_formats(raw: str, decimal_comma: bool, expected: str) -> None:
    assert det.parse_number(raw, decimal_comma) == Decimal(expected)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("Total A$ 12,400.00", "AUD"),
        ("Amount (R$) R$ 1.234,56", "BRL"),
        ("Rate Rs. 450 per sqm", "INR"),
        ("Price 12 500 MAD HT", "MAD"),
        ("Prix total 1 234,56 €", "EUR"),
        ("المبلغ 250 ر.ع.", "OMR"),
        ("Subtotal HK$ 9,800", "HKD"),
        ("Total ¥ 1,200,000", "JPY"),
        ("RM 2,400.00", "MYR"),
        ("Amount in INR 1,23,456.00", "INR"),
    ],
)
def test_world_currency_detection(text: str, code: str) -> None:
    assert det.currency_from_text(text) == code


def test_currency_words_that_are_also_english_words_need_a_number() -> None:
    assert det.currency_from_text("PEN DRIVE PROVIDED BY CLIENT") is None
    assert det.currency_from_text("ALL WORKS TO BE MEASURED NET") is None
    assert regions.currency_decimals("JPY") == 0 and regions.currency_decimals("KWD") == 3
    assert regions.currency_decimals("EUR") == 2 and regions.currency_decimals(None) == 2


@pytest.mark.parametrize(
    ("text", "style"),
    [
        ("Amount 1,23,456.00 and 12,34,567.50 and 4,56,789.00", "lakh"),
        ("Betrag 1.234,56 und 12.345,67 sowie 2.000,00", "eu"),
        ("Montant 1 234,56 et 12 345,67", "space"),
        ("Betrag 1'234.50 und 12'000.00", "swiss"),
        ("Amount 1,234.56 and 12,345.67", "en"),
        ("Amount R 1 234.56 and R 12 345.67", "space_dot"),
    ],
)
def test_number_style_detection(text: str, style: str) -> None:
    assert regions.detect_number_style(text) == style


# ---------------------------------------------------------------------------
# Units
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "unit"),
    [("SF", "ft2"), ("sq ft", "ft2"), ("CY", "yd3"), ("LF", "ft"), ("SY", "yd2"), ("EA", "nr"), ("Rmt", "m"),
     ("Sqm", "m2"), ("Cum", "m3"), ("Stk", "nr"), ("psch", "LS"), ("ff", "LS"), ("m²", "m2"), ("م2", "m2"),
     ("م.ط", "m"), ("عدد", "nr"), ("مقطوعية", "LS"), ("cbm", "m3"), ("lbs", "lb")],
)
def test_world_units(raw: str, unit: str) -> None:
    assert det.normalize_unit(raw) == unit


def test_imperial_to_metric_and_system() -> None:
    qty, unit = regions.to_metric(Decimal("100"), "ft2")
    assert unit == "m2" and qty == Decimal("9.290304")
    qty, unit = regions.to_metric(Decimal("10"), "yd3")
    assert unit == "m3" and round(qty, 4) == Decimal("7.6455")
    assert regions.to_metric(Decimal("5"), "m2") == (Decimal("5"), "m2")
    assert regions.measurement_system(["ft2", "yd3", "ft", "nr"]) == "imperial"
    assert regions.measurement_system(["m2", "m3", "m", "ft"]) == "mixed"
    assert regions.measurement_system(["m2", "m3", "nr", "LS"]) == "metric"
    assert regions.measurement_system(["nr", "LS"]) is None


# ---------------------------------------------------------------------------
# Measurement standards
# ---------------------------------------------------------------------------
def _codes(text: str) -> dict[str, str]:
    return {s["code"]: s["how"] for s in regions.detect_standards(text)}


def test_named_standards() -> None:
    found = _codes("Preambles: measured in accordance with NRM2 and, for civils, CESMM4.")
    assert found == {"NRM2": "named in the document", "CESMM": "named in the document"}
    assert "POMI" in _codes("Measured in accordance with the Principles of Measurement (International)")
    assert "SMM7" in _codes("Standard Method of Measurement of Building Works, 7th Edition")
    assert "IS1200" in _codes("Mode of measurement as per IS 1200")


def test_standards_inferred_from_codes() -> None:
    masterformat = "DIVISION 03 - CONCRETE\n03 30 00 Cast-in-place concrete\n03 20 00 Concrete reinforcing\n"
    assert _codes(masterformat) == {"MasterFormat": "inferred from section and item codes"}
    smm7 = "E10 In situ concrete\nE20 Formwork for in situ concrete\nE30 Reinforcement\nF10 Brick/block walling\n"
    assert "SMM7" in _codes(smm7)
    cesmm = "CLASS E: EARTHWORKS\nE425 Excavation\nE532 Filling\nE612 Disposal\n"
    assert "CESMM" in _codes(cesmm)


# ---------------------------------------------------------------------------
# Countries and tax
# ---------------------------------------------------------------------------
def test_country_detection() -> None:
    assert regions.detect_country("Main contractor, Riyadh. Tel +966 11 555 0000")[0] == "SA"
    assert regions.detect_country("GSTIN: 27AAACR5055K1ZK Pune, Maharashtra", "INR")[0] == "IN"
    assert regions.detect_country("Rechnung, München", "EUR")[0] == "DE"
    assert regions.detect_country("Nothing to see here", "EUR")[0] is None
    assert regions.detect_country("Quote", "OMR")[0] == "OM"


def _tax(country: str | None, schema: str, doc: dict, text: str) -> tuple[dict, list[str]]:
    return regions.tax_check(regions.COUNTRIES.get(country or ""), schema, doc, text)


def test_tax_at_the_country_rate_is_quiet() -> None:
    info, warnings = _tax("OM", "invoice", {"subtotal": 1000, "vat_total": 50}, "VAT 5% 50.000")
    assert warnings == [] and info["implied_rate"] == 5.0 and info["standard_rate"] == 5.0
    _, warnings = _tax("SA", "quote", {"subtotal": 2000, "tax": 300}, "VAT 15%")
    assert warnings == []


def test_wrong_country_rate_is_flagged() -> None:
    _, warnings = _tax("SA", "invoice", {"subtotal": 1000, "vat_total": 50}, "VAT @ 5%")
    assert warnings == ["the document charges 5.0% VAT; the standard rate in Saudi Arabia is 15%"]


def test_printed_rate_that_does_not_match_the_amount_is_flagged() -> None:
    _, warnings = _tax("GB", "boq", {"stated_subtotal": 10000, "stated_vat": 1500}, "VAT @ 20%")
    assert warnings[0] == "the VAT line is 15.0% of the subtotal, but the document says 20%"


def test_indian_cgst_and_sgst_add_up_to_gst() -> None:
    info, warnings = _tax("IN", "invoice", {"subtotal": 100000, "vat_total": 18000}, "CGST @ 9% 9,000\nSGST @ 9% 9,000")
    assert warnings == [] and info["printed_rates"] == [18.0]


def test_tax_in_a_country_without_vat_is_flagged() -> None:
    _, warnings = _tax("QA", "invoice", {"subtotal": 1000, "vat_total": 50}, "VAT 5%")
    assert warnings and "Qatar had no national VAT" in warnings[0]


def test_mixed_rate_invoice_checks_lines() -> None:
    doc = {"subtotal": 1150, "vat_total": 200, "line_items": [
        {"net_amount": 1000, "vat_rate": 20}, {"net_amount": 150, "vat_rate": 0}]}
    info, warnings = _tax("GB", "invoice", doc, "VAT @ 20%")
    assert warnings == [] and info["line_rates"] == [0.0, 20.0]
    doc["vat_total"] = 230
    _, warnings = _tax("GB", "invoice", doc, "VAT @ 20%")
    assert warnings == ["the VAT on the lines adds up to 200.0, but the document's VAT total is 230.0"]


# ---------------------------------------------------------------------------
# Whole documents
# ---------------------------------------------------------------------------
def _grid_doc(title: list[str], headers: list[str], rows: list[list[str]], footer: list[tuple[str, str]],
              cols: list[float] | None = None) -> bytes:
    c = Canvas()
    for i, line in enumerate(title):
        c.text(40, 50 + 14 * i, line, size=11 if i == 0 else 8.5)
    cols = cols or [40, 95, 300, 345, 405, 470, 555]
    align = ["l", "l", "l", "r", "r", "r"]
    h, top = 16.0, 60.0 + 14 * len(title)
    y, ys = top, [top]
    c.grid_row(cols, y, h, headers, ["l"] * len(headers))
    for row in rows:
        y += h
        ys.append(y)
        c.grid_row(cols, y, h, row, align)
    y += h
    ys.append(y)
    c.grid_lines(cols, top, y, ys)
    for label, value in footer:
        y += 14
        c.text(360, y, label)
        c.text(555, y, value, right=True)
    return c.bytes()


def _parse(pdf: bytes, schema: str) -> tuple[dict, dict, list[str]]:
    result = det.extract(pdf, schema)
    model, _ = validate_lenient(resolve_schema(schema), result.document)
    import json

    doc = json.loads(model.model_dump_json())
    region, warnings = regions.describe_region("\n".join(p.text for p in result.page_texts), schema, doc)
    return doc, region, warnings


def indian_boq() -> bytes:
    return _grid_doc(
        ["BILL OF QUANTITIES", "Project: Residential Tower, Pune, Maharashtra", "GSTIN: 27AAACR5055K1ZK",
         "Mode of measurement as per IS 1200. All amounts in INR."],
        ["Item", "Description", "Unit", "Qty", "Rate", "Amount"],
        [["", "EARTHWORK", "", "", "", ""],
         ["1.1", "Excavation in ordinary soil", "Cum", "1,250", "450.00", "5,62,500.00"],
         ["1.2", "Backfilling with approved earth", "Cum", "800", "220.00", "1,76,000.00"],
         ["", "CONCRETE", "", "", "", ""],
         ["2.1", "RCC M25 in columns", "Cum", "320", "7,850.00", "25,12,000.00"],
         ["2.2", "Shuttering to columns", "Sqm", "1,400", "650.00", "9,10,000.00"],
         ["2.3", "Coping to parapet", "Rmt", "210", "380.00", "79,800.00"]],
        [("Sub Total", "Rs. 42,40,300.00"), ("GST @ 18%", "Rs. 7,63,254.00"), ("Grand Total", "Rs. 50,03,554.00")],
    )


def test_indian_boq_with_lakh_numbers_and_gst() -> None:
    doc, region, warnings = _parse(indian_boq(), "boq")
    amounts = [i["amount"] for i in doc["items"]]
    assert amounts == [562500.0, 176000.0, 2512000.0, 910000.0, 79800.0]
    assert [i["unit"] for i in doc["items"]] == ["m3", "m3", "m3", "m2", "m"]
    assert doc["items"][0]["section"] == "EARTHWORK" and doc["items"][2]["section"] == "CONCRETE"
    assert doc["stated_subtotal"] == 4240300.0 and doc["stated_total"] == 5003554.0
    assert doc["totals_reconcile"] is True
    assert region["country"] == "IN" and region["currency"] == "INR"
    assert region["number_format"] == "1,23,456.78"
    assert region["tax"]["implied_rate"] == 18.0 and warnings == []
    assert [s["code"] for s in region["measurement_standards"]] == ["IS1200"]


def us_boq() -> bytes:
    return _grid_doc(
        ["BID SCHEDULE", "Project: Parking Structure, Houston, Texas", "Prepared to CSI MasterFormat 2020"],
        ["Code", "Description", "Unit", "Qty", "Unit Price", "Extension"],
        [["", "DIVISION 03 - CONCRETE", "", "", "", ""],
         ["03 30 00", "Cast-in-place concrete slab", "CY", "420", "$185.00", "$77,700.00"],
         ["03 20 00", "Concrete reinforcing", "LB", "38,000", "$1.25", "$47,500.00"],
         ["", "DIVISION 09 - FINISHES", "", "", "", ""],
         ["09 91 00", "Painting to walls", "SF", "12,500", "$1.80", "$22,500.00"],
         ["09 65 00", "Resilient base", "LF", "1,800", "$3.50", "$6,300.00"]],
        [("Total Bid", "$154,000.00")],
    )


def test_us_bid_in_imperial_units_with_masterformat_codes() -> None:
    doc, region, warnings = _parse(us_boq(), "boq")
    assert [i["item_code"] for i in doc["items"]] == ["03 30 00", "03 20 00", "09 91 00", "09 65 00"]
    assert [i["unit"] for i in doc["items"]] == ["yd3", "lb", "ft2", "ft"]
    assert doc["items"][0]["section"] == "DIVISION 03 - CONCRETE"
    assert doc["currency"] == "USD" and doc["totals_reconcile"] is True
    assert region["country"] == "US" and region["measurement_system"] == "imperial"
    assert region["measurement_standards"][0]["code"] == "MasterFormat"
    assert warnings == []


def german_invoice() -> bytes:
    return _grid_doc(
        ["RECHNUNG", "Bau GmbH, Hauptstrasse 5, 80331 München, Deutschland", "Invoice No: RE-2026-118",
         "Invoice Date: 03.11.2026"],
        ["Pos", "Description", "Unit", "Qty", "Unit Price", "Net Amount"],
        [["1", "Mauerwerk KS 17,5 cm", "m2", "120", "64,50", "7.740,00"],
         ["2", "Stahlbeton C30/37 Decke", "m3", "38", "285,00", "10.830,00"],
         ["3", "Baustelleneinrichtung", "psch", "1", "2.500,00", "2.500,00"]],
        [("Nettobetrag", "21.070,00 €"), ("MwSt 19 %", "4.003,30 €"), ("Gesamtbetrag", "25.073,30 €")],
    )


def test_german_invoice_with_decimal_commas_and_mwst() -> None:
    doc, region, warnings = _parse(german_invoice(), "invoice")
    assert [i["net_amount"] for i in doc["line_items"]] == [7740.0, 10830.0, 2500.0]
    assert doc["line_items"][2]["unit"] == "LS"
    assert doc["subtotal"] == 21070.0 and doc["vat_total"] == 4003.3 and doc["total"] == 25073.3
    assert region["country"] == "DE" and region["currency"] == "EUR"
    assert region["number_format"] == "1.234,56"
    assert region["tax"]["name"] == "MwSt" and region["tax"]["implied_rate"] == 19.0
    assert warnings == []


def saudi_quote_charging_five_percent() -> bytes:
    return _grid_doc(
        ["QUOTATION", "Al Noor Trading Est., Riyadh, Kingdom of Saudi Arabia", "Quote No: Q-7781", "Currency: SAR"],
        ["Item", "Description", "Unit", "Qty", "Unit Price", "Amount"],
        [["1", "Precast boundary wall panel", "nr", "40", "1,150.00", "46,000.00"],
         ["2", "Installation", "LS", "1", "6,000.00", "6,000.00"]],
        [("Subtotal", "SAR 52,000.00"), ("VAT 5%", "SAR 2,600.00"), ("Total", "SAR 54,600.00")],
    )


def test_quote_with_the_wrong_vat_rate_for_its_country_warns() -> None:
    _, region, warnings = _parse(saudi_quote_charging_five_percent(), "quote")
    assert region["country"] == "SA"
    assert warnings == ["the document charges 5.0% VAT; the standard rate in Saudi Arabia is 15%"]


def test_region_is_returned_by_the_api(services) -> None:
    from fastapi.testclient import TestClient

    from src.main import create_app

    with TestClient(create_app(services)) as client:
        admin = {"X-Admin-Token": "admin-secret"}
        key = client.post("/admin/keys", json={"customer": "pune-builders", "plan": "prepaid", "credits": 5},
                          headers=admin).json()
        resp = client.post("/v1/parse", headers={"Authorization": f"Bearer {key['api_key']}"},
                           files={"file": ("boq.pdf", indian_boq(), "application/pdf")},
                           data={"schema": "boq", "output_format": "json"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["region"]["country"] == "IN" and body["region"]["currency_decimals"] == 2
        assert body["document"]["totals_reconcile"] is True

        xlsx = client.post("/v1/export/xlsx", json={"schema": "boq", "document": {
            "currency": "JPY", "items": [{"description": "Formwork", "unit": "m2", "qty": 10, "rate": 4200, "amount": 42000}]}})
        assert xlsx.status_code == 200
        import io
        import zipfile

        styles = zipfile.ZipFile(io.BytesIO(xlsx.content)).read("xl/styles.xml").decode()
        assert 'formatCode="#,##0"' in styles
