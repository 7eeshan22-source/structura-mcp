"""Worldwide document conventions: currencies, tax rates, number styles, units and BoQ standards.

Everything here is used to *read* and *check* documents, never to change the amounts they print.
Tax rates are the standard national rates as known in mid-2026; a printed rate that is not on the
list only produces a warning, because reduced rates, zero rates and local taxes exist everywhere.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

RATES_AS_OF = "2026-06"


# ---------------------------------------------------------------------------
# Currencies (ISO 4217 minor units)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Currency:
    code: str
    decimals: int
    name: str
    countries: tuple[str, ...] = ()


_CURRENCY_ROWS: tuple[tuple[str, int, str, str], ...] = (
    # code, decimals, name, countries (ISO 3166 alpha-2, space separated)
    ("OMR", 3, "Omani rial", "OM"), ("AED", 2, "UAE dirham", "AE"), ("SAR", 2, "Saudi riyal", "SA"),
    ("QAR", 2, "Qatari riyal", "QA"), ("KWD", 3, "Kuwaiti dinar", "KW"), ("BHD", 3, "Bahraini dinar", "BH"),
    ("JOD", 3, "Jordanian dinar", "JO"), ("IQD", 3, "Iraqi dinar", "IQ"), ("LYD", 3, "Libyan dinar", "LY"),
    ("TND", 3, "Tunisian dinar", "TN"), ("EGP", 2, "Egyptian pound", "EG"), ("LBP", 2, "Lebanese pound", "LB"),
    ("MAD", 2, "Moroccan dirham", "MA"), ("DZD", 2, "Algerian dinar", "DZ"), ("TRY", 2, "Turkish lira", "TR"),
    ("ILS", 2, "Israeli shekel", "IL"),
    ("USD", 2, "US dollar", "US"), ("CAD", 2, "Canadian dollar", "CA"), ("MXN", 2, "Mexican peso", "MX"),
    ("BRL", 2, "Brazilian real", "BR"), ("ARS", 2, "Argentine peso", "AR"), ("CLP", 0, "Chilean peso", "CL"),
    ("COP", 2, "Colombian peso", "CO"), ("PEN", 2, "Peruvian sol", "PE"),
    ("EUR", 2, "Euro", "DE FR IT ES NL BE PT AT IE FI GR"), ("GBP", 2, "Pound sterling", "GB"),
    ("CHF", 2, "Swiss franc", "CH"), ("SEK", 2, "Swedish krona", "SE"), ("NOK", 2, "Norwegian krone", "NO"),
    ("DKK", 2, "Danish krone", "DK"), ("ISK", 0, "Icelandic krona", "IS"), ("PLN", 2, "Polish zloty", "PL"),
    ("CZK", 2, "Czech koruna", "CZ"), ("HUF", 2, "Hungarian forint", "HU"), ("RON", 2, "Romanian leu", "RO"),
    ("BGN", 2, "Bulgarian lev", "BG"), ("RUB", 2, "Russian rouble", "RU"), ("UAH", 2, "Ukrainian hryvnia", "UA"),
    ("KZT", 2, "Kazakh tenge", "KZ"), ("AZN", 2, "Azerbaijani manat", "AZ"), ("UZS", 2, "Uzbek som", "UZ"),
    ("INR", 2, "Indian rupee", "IN"), ("PKR", 2, "Pakistani rupee", "PK"), ("BDT", 2, "Bangladeshi taka", "BD"),
    ("LKR", 2, "Sri Lankan rupee", "LK"), ("NPR", 2, "Nepalese rupee", "NP"), ("MUR", 2, "Mauritian rupee", "MU"),
    ("CNY", 2, "Chinese yuan", "CN"), ("HKD", 2, "Hong Kong dollar", "HK"), ("TWD", 2, "New Taiwan dollar", "TW"),
    ("JPY", 0, "Japanese yen", "JP"), ("KRW", 0, "South Korean won", "KR"), ("SGD", 2, "Singapore dollar", "SG"),
    ("MYR", 2, "Malaysian ringgit", "MY"), ("THB", 2, "Thai baht", "TH"), ("IDR", 2, "Indonesian rupiah", "ID"),
    ("PHP", 2, "Philippine peso", "PH"), ("VND", 0, "Vietnamese dong", "VN"), ("MMK", 2, "Myanmar kyat", "MM"),
    ("AUD", 2, "Australian dollar", "AU"), ("NZD", 2, "New Zealand dollar", "NZ"),
    ("ZAR", 2, "South African rand", "ZA"), ("NGN", 2, "Nigerian naira", "NG"), ("KES", 2, "Kenyan shilling", "KE"),
    ("GHS", 2, "Ghanaian cedi", "GH"), ("TZS", 2, "Tanzanian shilling", "TZ"), ("UGX", 0, "Ugandan shilling", "UG"),
    ("ETB", 2, "Ethiopian birr", "ET"), ("RWF", 0, "Rwandan franc", "RW"), ("ZMW", 2, "Zambian kwacha", "ZM"),
    ("XOF", 0, "West African CFA franc", ""), ("XAF", 0, "Central African CFA franc", ""),
)
CURRENCIES: dict[str, Currency] = {
    code: Currency(code, dec, name, tuple(c for c in countries.split() if c))
    for code, dec, name, countries in _CURRENCY_ROWS
}
# ISO codes that are also everyday words in upper-case documents ("PEN", "MAD", "COP"...). They count
# only when written right next to a number, e.g. "MAD 12,500" or "4 300 MAD".
AMBIGUOUS_CODES = frozenset({"MAD", "PEN", "COP", "PHP", "ALL", "TOP", "CUP", "GEL", "BAM", "SOS"})
SAFE_CODES = tuple(c for c in CURRENCIES if c not in AMBIGUOUS_CODES)


def currency_decimals(code: str | None) -> int:
    cur = CURRENCIES.get((code or "").upper())
    return cur.decimals if cur else 2


# Symbols and local spellings. Order matters: longer prefixed dollars before the bare "$".
SYMBOL_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"US\$", "USD"), (r"A\$|AU\$", "AUD"), (r"C\$|CA\$", "CAD"), (r"NZ\$", "NZD"), (r"S\$", "SGD"),
    (r"HK\$", "HKD"), (r"NT\$", "TWD"), (r"R\$", "BRL"), (r"MX\$", "MXN"),
    (r"\$", "USD"), (r"€", "EUR"), (r"£", "GBP"), (r"₹", "INR"), (r"¥", "JPY"), (r"₦", "NGN"),
    (r"₩", "KRW"), (r"₱", "PHP"), (r"₺", "TRY"), (r"₽", "RUB"), (r"₫", "VND"), (r"฿", "THB"),
    (r"₴", "UAH"), (r"₪", "ILS"), (r"₸", "KZT"), (r"৳", "BDT"), (r"₵", "GHS"),
    (r"(?<![A-Za-z])Rs\.?(?=\s?\d)|\bRupees?\b", "INR"),
    (r"\bRM(?=\s?\d)", "MYR"), (r"\bzł\b|\bzl(?=\s?\d)", "PLN"), (r"\bKč\b", "CZK"),
    (r"(?<![A-Za-z])Ft(?=\s?\d)|(?<=\d)\s?Ft\b", "HUF"), (r"\blei\b", "RON"),
    (r"\bEuros?\b", "EUR"), (r"\bPounds?\s+sterling\b", "GBP"), (r"\bdollars?\b", "USD"),
    (r"\bRand\b|(?<![A-Za-z])R(?=\s?\d{1,3}(?:[ ,]\d{3})+(?:[.,]\d{2})?\b)", "ZAR"),
    (r"\bNaira\b", "NGN"), (r"\bKSh(?=\s?\d)|\bKshs?\.?(?=\s?\d)", "KES"), (r"\bTaka\b|\bTk\.?(?=\s?\d)", "BDT"),
    (r"\bYuan\b|\bRMB\b", "CNY"), (r"\bRupiah\b|\bRp\.?(?=\s?\d)", "IDR"), (r"\bBaht\b", "THB"),
    (r"\bDirhams?\b", "AED"), (r"\bSwiss\s+francs?\b|\bFr\.(?=\s?\d)|\bSFr\.?", "CHF"),
    # Arabic abbreviations (Gulf and Egypt).
    (r"ر\.?\s?ع\.?", "OMR"), (r"د\.?\s?إ\.?", "AED"), (r"ر\.?\s?س\.?", "SAR"), (r"ر\.?\s?ق\.?", "QAR"),
    (r"د\.?\s?ك\.?", "KWD"), (r"د\.?\s?ب\.?", "BHD"), (r"ج\.?\s?م\.?", "EGP"),
)
_SYMBOL_RES = tuple((re.compile(p), c) for p, c in SYMBOL_PATTERNS)
_AMBIG_RES = tuple(
    (re.compile(rf"\b{c}\s?\d|\d\s?{c}\b"), c) for c in sorted(AMBIGUOUS_CODES) if c in CURRENCIES
)
_SAFE_CODE_RE = re.compile(r"\b(" + "|".join(SAFE_CODES) + r")\b")


def currency_counts(text: str) -> dict[str, int]:
    """How often each currency is written in the text, by ISO code, symbol or local spelling."""
    counts: dict[str, int] = {}
    for m in _SAFE_CODE_RE.finditer(text):
        counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    rest = text
    for pattern, code in _SYMBOL_RES:
        n = len(pattern.findall(rest))
        if n:
            counts[code] = counts.get(code, 0) + n
            rest = pattern.sub(" ", rest)  # "A$" must not also count as "$"
    for pattern, code in _AMBIG_RES:
        n = len(pattern.findall(text))
        if n:
            counts[code] = counts.get(code, 0) + n
    return counts


# A currency mark next to a number cell ("Rs. 1,200", "1.200 zł", "RM 50"), stripped before parsing.
_LETTER_SYMBOLS = r"US\$|A\$|AU\$|C\$|CA\$|NZ\$|S\$|HK\$|NT\$|R\$|MX\$|Rs\.?|RM|zł|zl|Kč|Ft|KSh|Kshs?\.?|Tk\.?|Rp\.?|Fr\.|SFr\.?|lei|R"
_ALL_CODES = "|".join(CURRENCIES)
CELL_CURRENCY_STRIP = re.compile(
    rf"^\s*(?:{_LETTER_SYMBOLS}|{_ALL_CODES})\s*(?=[\d(.\-])|(?<=[\d)])\s*(?:{_LETTER_SYMBOLS}|{_ALL_CODES})\s*$"
)
SYMBOL_CHARS = "$€£₹¥₦₩₱₺₽₫฿₴₪₸৳₵"


# ---------------------------------------------------------------------------
# Countries: tax, number style, units
# ---------------------------------------------------------------------------
NUMBER_STYLES = {
    "en": "1,234.56",
    "eu": "1.234,56",
    "space": "1 234,56",
    "space_dot": "1 234.56",
    "swiss": "1'234.56",
    "lakh": "1,23,456.78",
}


@dataclass(frozen=True)
class Country:
    code: str
    name: str
    currency: str
    tax_name: str | None
    standard_rate: Decimal | None
    other_rates: tuple[Decimal, ...] = ()
    number_style: str = "en"
    units: str = "metric"
    words: tuple[str, ...] = ()
    phone: str | None = None
    tax_ids: tuple[str, ...] = ()
    standards: tuple[str, ...] = field(default=())

    def known_rates(self) -> list[Decimal]:
        rates = [self.standard_rate, *self.other_rates] if self.standard_rate is not None else list(self.other_rates)
        return [r for r in rates if r is not None]


def _c(code: str, name: str, currency: str, tax: str | None, rate: str | None, others: str = "",
       style: str = "en", units: str = "metric", words: str = "", phone: str | None = None,
       tax_ids: str = "", standards: str = "") -> Country:
    return Country(
        code, name, currency, tax, Decimal(rate) if rate else None,
        tuple(Decimal(r) for r in others.split()), style, units,
        tuple(w.strip() for w in words.split("|") if w.strip()), phone,
        tuple(t for t in tax_ids.split() if t), tuple(s for s in standards.split() if s),
    )


COUNTRIES: dict[str, Country] = {c.code: c for c in (
    # Gulf and Middle East
    _c("OM", "Oman", "OMR", "VAT", "5", words="Oman|Muscat|Sohar|Salalah|Nizwa|Duqm|Barka|Seeb|Ibri", phone="968", standards="POMI CESMM SMM7"),
    _c("AE", "United Arab Emirates", "AED", "VAT", "5", words="United Arab Emirates|UAE|U.A.E.|Dubai|Abu Dhabi|Sharjah|Ajman|Ras Al Khaimah|Fujairah",
       phone="971", tax_ids="TRN", standards="POMI CESMM SMM7 NRM2"),
    _c("SA", "Saudi Arabia", "SAR", "VAT", "15", words="Saudi Arabia|KSA|K.S.A.|Riyadh|Jeddah|Dammam|Al Khobar|Makkah|Madinah|NEOM",
       phone="966", standards="POMI CESMM SMM7"),
    _c("BH", "Bahrain", "BHD", "VAT", "10", words="Bahrain|Manama|Muharraq", phone="973", standards="POMI SMM7"),
    _c("QA", "Qatar", "QAR", None, None, words="Qatar|Doha|Lusail|Al Wakrah", phone="974", standards="POMI CESMM QCS"),
    _c("KW", "Kuwait", "KWD", None, None, words="Kuwait", phone="965", standards="POMI SMM7"),
    _c("JO", "Jordan", "JOD", "GST", "16", words="Jordan|Amman|Aqaba", phone="962"),
    _c("IQ", "Iraq", "IQD", None, None, words="Iraq|Baghdad|Erbil|Basra|Kurdistan", phone="964"),
    _c("LB", "Lebanon", "LBP", "VAT", "11", words="Lebanon|Beirut", phone="961"),
    _c("EG", "Egypt", "EGP", "VAT", "14", "5", words="Egypt|Cairo|Giza|New Administrative Capital", phone="20"),
    _c("TR", "Türkiye", "TRY", "KDV", "20", "1 10", style="eu", words="Turkey|Türkiye|Istanbul|İstanbul|Ankara|Izmir|İzmir", phone="90"),
    _c("IL", "Israel", "ILS", "VAT", "18", words="Israel|Tel Aviv|Haifa", phone="972"),
    _c("MA", "Morocco", "MAD", "TVA", "20", "7 10 14", style="space", words="Morocco|Maroc|Casablanca|Rabat|Marrakech|Tanger", phone="212"),
    # South Asia
    _c("IN", "India", "INR", "GST", "18", "5 12 28 40", style="lakh",
       words="India|Mumbai|New Delhi|Delhi|Bengaluru|Bangalore|Chennai|Hyderabad|Kolkata|Pune|Ahmedabad|Kerala|Gujarat|Maharashtra|Karnataka|Tamil Nadu",
       phone="91", tax_ids="GSTIN", standards="IS1200 CPWD"),
    _c("PK", "Pakistan", "PKR", "Sales tax", "18", "16", style="lakh", words="Pakistan|Karachi|Lahore|Islamabad|Rawalpindi|Faisalabad",
       phone="92", tax_ids="NTN STRN"),
    _c("BD", "Bangladesh", "BDT", "VAT", "15", "5 7.5 10", style="lakh", words="Bangladesh|Dhaka|Chittagong|Chattogram", phone="880", tax_ids="BIN"),
    _c("LK", "Sri Lanka", "LKR", "VAT", "18", words="Sri Lanka|Colombo|Kandy", phone="94"),
    _c("NP", "Nepal", "NPR", "VAT", "13", style="lakh", words="Nepal|Kathmandu|Pokhara", phone="977"),
    # Europe
    _c("GB", "United Kingdom", "GBP", "VAT", "20", "5", words="United Kingdom|UK|U.K.|England|Scotland|Wales|London|Manchester|Birmingham|Leeds|Glasgow|Edinburgh|Bristol",
       phone="44", standards="NRM1 NRM2 NRM3 SMM7 CESMM"),
    _c("IE", "Ireland", "EUR", "VAT", "23", "13.5 9", words="Ireland|Dublin|Cork|Galway|Limerick", phone="353", standards="ARM4 SMM7"),
    _c("DE", "Germany", "EUR", "MwSt", "19", "7", style="eu", words="Germany|Deutschland|Berlin|München|Munich|Hamburg|Frankfurt|Köln|Stuttgart|Düsseldorf",
       phone="49", tax_ids="USt-IdNr", standards="VOB DIN276"),
    _c("FR", "France", "EUR", "TVA", "20", "10 5.5", style="space", words="France|Paris|Lyon|Marseille|Toulouse|Bordeaux|Lille|Nantes", phone="33"),
    _c("IT", "Italy", "EUR", "IVA", "22", "10 4", style="eu", words="Italy|Italia|Roma|Rome|Milano|Milan|Torino|Napoli", phone="39"),
    _c("ES", "Spain", "EUR", "IVA", "21", "10", style="eu", words="Spain|España|Madrid|Barcelona|Valencia|Sevilla|Bilbao", phone="34"),
    _c("NL", "Netherlands", "EUR", "BTW", "21", "9", style="eu", words="Netherlands|Nederland|Amsterdam|Rotterdam|Utrecht|Den Haag", phone="31"),
    _c("BE", "Belgium", "EUR", "BTW", "21", "6 12", style="eu", words="Belgium|België|Belgique|Brussels|Bruxelles|Antwerp|Antwerpen|Gent", phone="32"),
    _c("PT", "Portugal", "EUR", "IVA", "23", "6 13", style="space", words="Portugal|Lisbon|Lisboa|Porto", phone="351"),
    _c("AT", "Austria", "EUR", "USt", "20", "10 13", style="eu", words="Austria|Österreich|Wien|Vienna|Graz|Linz|Salzburg", phone="43"),
    _c("CH", "Switzerland", "CHF", "MWST", "8.1", "2.6 3.8", style="swiss", words="Switzerland|Schweiz|Suisse|Zürich|Zurich|Genève|Geneva|Basel|Bern|Lausanne",
       phone="41", standards="NPK"),
    _c("SE", "Sweden", "SEK", "Moms", "25", "12 6", style="space", words="Sweden|Sverige|Stockholm|Göteborg|Malmö", phone="46"),
    _c("NO", "Norway", "NOK", "MVA", "25", "15 12", style="space", words="Norway|Norge|Oslo|Bergen|Trondheim", phone="47"),
    _c("DK", "Denmark", "DKK", "Moms", "25", style="eu", words="Denmark|Danmark|Copenhagen|København|Aarhus", phone="45"),
    _c("FI", "Finland", "EUR", "ALV", "25.5", "14 10", style="space", words="Finland|Suomi|Helsinki|Espoo|Tampere", phone="358"),
    _c("PL", "Poland", "PLN", "VAT", "23", "8 5", style="space", words="Poland|Polska|Warszawa|Warsaw|Kraków|Krakow|Wrocław|Gdańsk", phone="48"),
    _c("CZ", "Czechia", "CZK", "DPH", "21", "12", style="space", words="Czech Republic|Czechia|Praha|Prague|Brno", phone="420"),
    _c("GR", "Greece", "EUR", "VAT", "24", "13 6", style="eu", words="Greece|Athens|Thessaloniki", phone="30"),
    _c("RO", "Romania", "RON", "TVA", "21", "11", style="eu", words="Romania|România|Bucharest|București|Cluj", phone="40"),
    # Americas
    _c("US", "United States", "USD", "Sales tax", None, units="imperial",
       words="United States|USA|U.S.A.|New York|Los Angeles|California|Texas|Florida|Chicago|Houston|Seattle|Washington, DC|Boston|Atlanta",
       phone="1", standards="MasterFormat UniFormat"),
    _c("CA", "Canada", "CAD", "GST/HST", "5", "13 15", units="mixed",
       words="Canada|Ontario|Toronto|Vancouver|British Columbia|Montréal|Montreal|Québec|Quebec|Calgary|Alberta|Ottawa",
       phone="1", standards="MasterFormat"),
    _c("MX", "Mexico", "MXN", "IVA", "16", "8", words="Mexico|México|Ciudad de México|Monterrey|Guadalajara", phone="52", tax_ids="RFC"),
    _c("BR", "Brazil", "BRL", None, None, style="eu", words="Brazil|Brasil|São Paulo|Rio de Janeiro|Brasília", phone="55", tax_ids="CNPJ"),
    # Asia Pacific
    _c("SG", "Singapore", "SGD", "GST", "9", words="Singapore", phone="65", tax_ids="UEN", standards="SMM"),
    _c("MY", "Malaysia", "MYR", "SST", "8", "6 10", words="Malaysia|Kuala Lumpur|Johor|Penang|Selangor", phone="60", standards="SMM2"),
    _c("HK", "Hong Kong", "HKD", None, None, words="Hong Kong|Kowloon", phone="852", standards="HKSMM4"),
    _c("CN", "China", "CNY", "VAT", "13", "9 6", words="China|Beijing|Shanghai|Shenzhen|Guangzhou|Chengdu", phone="86"),
    _c("JP", "Japan", "JPY", "Consumption tax", "10", "8", words="Japan|Tokyo|Osaka|Yokohama|Nagoya", phone="81"),
    _c("KR", "South Korea", "KRW", "VAT", "10", words="Korea|Seoul|Busan|Incheon", phone="82"),
    _c("PH", "Philippines", "PHP", "VAT", "12", words="Philippines|Manila|Cebu|Davao|Makati", phone="63", tax_ids="TIN"),
    _c("TH", "Thailand", "THB", "VAT", "7", words="Thailand|Bangkok|Chiang Mai|Phuket", phone="66"),
    _c("ID", "Indonesia", "IDR", "PPN", "12", "11", style="eu", words="Indonesia|Jakarta|Surabaya|Bandung|Bali", phone="62", tax_ids="NPWP"),
    _c("VN", "Vietnam", "VND", "VAT", "10", "8 5", style="eu", words="Vietnam|Viet Nam|Hanoi|Ha Noi|Ho Chi Minh", phone="84"),
    _c("AU", "Australia", "AUD", "GST", "10", words="Australia|Sydney|Melbourne|Brisbane|Perth|Adelaide|Canberra|NSW|Victoria|Queensland",
       phone="61", tax_ids="ABN", standards="ASMM"),
    _c("NZ", "New Zealand", "NZD", "GST", "15", words="New Zealand|Auckland|Wellington|Christchurch", phone="64", tax_ids="NZBN"),
    # Africa
    _c("ZA", "South Africa", "ZAR", "VAT", "15", style="space_dot", words="South Africa|Johannesburg|Cape Town|Durban|Pretoria|Gauteng",
       phone="27", standards="ASAQS"),
    _c("NG", "Nigeria", "NGN", "VAT", "7.5", words="Nigeria|Lagos|Abuja|Port Harcourt", phone="234", standards="SMM7 CESMM"),
    _c("KE", "Kenya", "KES", "VAT", "16", "8", words="Kenya|Nairobi|Mombasa|Kisumu", phone="254", tax_ids="KRA", standards="SMM7 CESMM"),
    _c("TZ", "Tanzania", "TZS", "VAT", "18", words="Tanzania|Dar es Salaam|Dodoma|Arusha", phone="255"),
    _c("UG", "Uganda", "UGX", "VAT", "18", words="Uganda|Kampala|Entebbe", phone="256"),
)}

_COUNTRY_WORD_RES: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    c.code: [(w, re.compile(r"(?<![A-Za-z])" + re.escape(w) + r"(?![A-Za-z])")) for w in c.words]
    for c in COUNTRIES.values()
}


def detect_country(text: str, currency: str | None = None) -> tuple[str | None, list[str]]:
    """Best-guess country of the document, with the evidence used."""
    scores: dict[str, float] = {}
    evidence: dict[str, list[str]] = {}

    def add(code: str, points: float, why: str) -> None:
        scores[code] = scores.get(code, 0) + points
        evidence.setdefault(code, []).append(why)

    for code, patterns in _COUNTRY_WORD_RES.items():
        for word, pat in patterns:
            n = len(pat.findall(text))
            if n:
                add(code, min(n, 3), f"mentions {word}")
    for c in COUNTRIES.values():
        if c.phone and c.phone != "1" and re.search(rf"\+\s?{c.phone}[\s\-(]", text):
            add(c.code, 2, f"phone code +{c.phone}")
        for tax_id in c.tax_ids:
            if re.search(rf"\b{re.escape(tax_id)}\b", text):
                add(c.code, 3, f"tax number label {tax_id}")
    if currency and currency in CURRENCIES:
        owners = CURRENCIES[currency].countries
        if len(owners) == 1:
            add(owners[0], 4, f"currency {currency}")
        else:
            for owner in owners:
                if owner in scores:
                    add(owner, 1, f"currency {currency}")
    if not scores:
        return None, []
    best = max(scores, key=scores.__getitem__)
    return best, evidence[best]


# ---------------------------------------------------------------------------
# Number styles
# ---------------------------------------------------------------------------
_STYLE_RES = {
    "lakh": re.compile(r"(?<![\d,.])\d{1,2},\d{2},\d{3}(?:,\d{2},\d{3})*(?:\.\d{1,3})?(?![\d,])"),
    "eu": re.compile(r"(?<![\d.,])\d{1,3}(?:\.\d{3})+,\d{1,3}(?![\d.,])"),
    "space": re.compile(r"(?<![\d.,])\d{1,3}(?:[    ]\d{3})+,\d{1,3}(?![\d.,])"),
    "space_dot": re.compile(r"(?<![\d.,])\d{1,3}(?:[    ]\d{3})+\.\d{2}(?![\d.,])"),
    "swiss": re.compile(r"(?<![\d.,'])\d{1,3}(?:['’]\d{3})+(?:\.\d{1,3})?(?![\d'’])"),
    "en": re.compile(r"(?<![\d.,])\d{1,3}(?:,\d{3})+\.\d{1,3}(?![\d.,])"),
}


def detect_number_style(text: str) -> str | None:
    counts = {name: len(rx.findall(text)) for name, rx in _STYLE_RES.items()}
    if counts["lakh"] and counts["lakh"] * 4 >= counts["eu"] + counts["space"]:
        return "lakh"
    best = max(counts, key=counts.__getitem__)
    return best if counts[best] else None


# ---------------------------------------------------------------------------
# Units
# ---------------------------------------------------------------------------
UNIT_ALIASES: dict[str, str] = {
    # Imperial / US customary
    "sf": "ft2", "s.f.": "ft2", "s.f": "ft2", "sq ft": "ft2", "sq.ft": "ft2", "sq.ft.": "ft2", "sq. ft.": "ft2", "sq. ft": "ft2",
    "sqft": "ft2", "sft": "ft2", "ft²": "ft2", "ft2": "ft2", "ft^2": "ft2",
    "sy": "yd2", "s.y.": "yd2", "sq yd": "yd2", "sq.yd": "yd2", "sq.yd.": "yd2", "sqyd": "yd2", "yd²": "yd2", "yd2": "yd2",
    "cy": "yd3", "c.y.": "yd3", "cu yd": "yd3", "cu.yd": "yd3", "cu.yd.": "yd3", "cuyd": "yd3", "yd³": "yd3", "yd3": "yd3",
    "cf": "ft3", "c.f.": "ft3", "cu ft": "ft3", "cu.ft": "ft3", "cu.ft.": "ft3", "cft": "ft3", "ft³": "ft3", "ft3": "ft3",
    "lf": "ft", "l.f.": "ft", "l.f": "ft", "lin ft": "ft", "lin.ft": "ft", "lin. ft.": "ft", "rft": "ft", "r.ft": "ft", "r.ft.": "ft",
    "rft.": "ft", "ft": "ft", "ft.": "ft", "feet": "ft", "foot": "ft", "yd": "yd", "yds": "yd", "yard": "yd", "yards": "yd",
    "in": "in", "in.": "in", "inch": "in", "inches": "in", "lb": "lb", "lbs": "lb", "lb.": "lb", "gal": "gal", "gals": "gal",
    "gallon": "gal", "gallons": "gal", "acre": "acre", "acres": "acre", "ac": "acre",
    # Metric spellings from South Asia, Europe and elsewhere
    "rmt": "m", "r.m.": "m", "rm.": "m", "mtr": "m", "mtrs": "m", "metre": "m", "meter": "m", "metres": "m", "meters": "m",
    "running metre": "m", "running meter": "m", "lfm": "m", "lfdm": "m", "m.l.": "m",
    "sqmt": "m2", "sq.mt": "m2", "sq.mt.": "m2", "sq mtr": "m2", "sq.mtr": "m2", "smt": "m2", "qm": "m2", "m2.": "m2",
    "cumt": "m3", "cu.mt": "m3", "cu.mt.": "m3", "cbm": "m3", "m3.": "m3",
    "ha": "ha", "hectare": "ha", "hectares": "ha", "kl": "kl",
    # Lump sums and counts in other languages
    "stk": "nr", "stk.": "nr", "st.": "nr", "stück": "nr", "u": "nr", "ud": "nr", "ud.": "nr", "und": "nr", "u.": "nr",
    "unité": "nr", "pce": "nr", "pièce": "nr", "pz": "nr", "pz.": "nr", "nos": "nr",
    "psch": "LS", "pausch": "LS", "pauschal": "LS", "ff": "LS", "forfait": "LS", "ens": "LS", "gl": "LS", "global": "LS",
    "pa": "LS", "a corpo": "LS",
    # Arabic
    "م2": "m2", "م٢": "m2", "م²": "m2", "م3": "m3", "م٣": "m3", "م³": "m3", "م.ط": "m", "م ط": "m", "م.ط.": "m", "متر طولي": "m",
    "متر مربع": "m2", "متر مكعب": "m3", "عدد": "nr", "مقطوعية": "LS", "مقطوع": "LS", "طن": "t", "كجم": "kg", "كغ": "kg",
    "لتر": "l", "يوم": "day", "شهر": "month",
}
IMPERIAL_UNITS = frozenset({"ft", "ft2", "ft3", "yd", "yd2", "yd3", "in", "lb", "gal", "acre"})
METRIC_UNITS = frozenset({"m", "m2", "m3", "mm", "cm", "km", "kg", "t", "l", "kl", "ha"})
EXTRA_KNOWN_UNITS = IMPERIAL_UNITS | {"ha", "kl", "cm"}
TO_METRIC: dict[str, tuple[Decimal, str]] = {
    "ft": (Decimal("0.3048"), "m"), "ft2": (Decimal("0.09290304"), "m2"), "ft3": (Decimal("0.028316846592"), "m3"),
    "yd": (Decimal("0.9144"), "m"), "yd2": (Decimal("0.83612736"), "m2"), "yd3": (Decimal("0.764554857984"), "m3"),
    "in": (Decimal("0.0254"), "m"), "lb": (Decimal("0.45359237"), "kg"), "gal": (Decimal("3.785411784"), "l"),
    "acre": (Decimal("4046.8564224"), "m2"),
}


def to_metric(qty: Decimal | None, unit: str | None) -> tuple[Decimal | None, str | None]:
    """Metric equivalent of an imperial quantity (US gallons); metric units are returned unchanged."""
    if qty is None or unit not in TO_METRIC:
        return qty, unit
    factor, metric_unit = TO_METRIC[unit]
    return qty * factor, metric_unit


def measurement_system(units: list[str | None]) -> str | None:
    imperial = sum(1 for u in units if u in IMPERIAL_UNITS)
    metric = sum(1 for u in units if u in METRIC_UNITS)
    if not imperial and not metric:
        return None
    if imperial and metric:
        small = min(imperial, metric) / (imperial + metric)
        if small >= 0.1:
            return "mixed"
    return "imperial" if imperial > metric else "metric"


# ---------------------------------------------------------------------------
# BoQ measurement standards
# ---------------------------------------------------------------------------
STANDARDS: dict[str, str] = {
    "NRM1": "RICS New Rules of Measurement 1 (cost estimates and cost plans)",
    "NRM2": "RICS New Rules of Measurement 2 (detailed measurement for building works)",
    "NRM3": "RICS New Rules of Measurement 3 (maintenance works)",
    "SMM7": "Standard Method of Measurement of Building Works, 7th edition",
    "CESMM": "Civil Engineering Standard Method of Measurement",
    "POMI": "Principles of Measurement (International) for Works of Construction",
    "MasterFormat": "CSI MasterFormat (US and Canada)",
    "UniFormat": "CSI UniFormat elemental classification",
    "IS1200": "Indian Standard IS 1200, method of measurement of building and civil works",
    "CPWD": "CPWD specifications and Delhi Schedule of Rates (India)",
    "ARM4": "Agreed Rules of Measurement, 4th edition (Ireland)",
    "ASMM": "Australian Standard Method of Measurement of Building Works",
    "ASAQS": "Standard System of Measuring Building Work (South Africa)",
    "HKSMM4": "Hong Kong Standard Method of Measurement, 4th edition",
    "QCS": "Qatar Construction Specifications",
    "SMM2": "Malaysian Standard Method of Measurement, 2nd edition",
    "DIN276": "DIN 276 building cost groups (Germany)",
    "VOB": "VOB/C contract conditions and measurement rules (Germany)",
    "NPK": "Normpositionen-Katalog (Switzerland)",
}
_STATED: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("NRM1", re.compile(r"\bNRM\s?1\b|New Rules of Measurement[^\n]{0,40}\b(?:1|one)\b|Order of cost estimating", re.I)),
    ("NRM2", re.compile(r"\bNRM\s?2\b|New Rules of Measurement[^\n]{0,40}\b(?:2|two)\b|Detailed measurement for building works", re.I)),
    ("NRM3", re.compile(r"\bNRM\s?3\b", re.I)),
    ("SMM7", re.compile(r"\bSMM\s?7\b|Standard Method of Measurement[^\n]{0,40}\b(?:7th|seventh)\b", re.I)),
    ("CESMM", re.compile(r"\bCESMM\s?\d?\b|Civil Engineering Standard Method of Measurement", re.I)),
    ("POMI", re.compile(r"\bPOMI\b|Principles of Measurement\s*\(?\s*International", re.I)),
    ("MasterFormat", re.compile(r"\bMaster\s?Format\b", re.I)),
    ("UniFormat", re.compile(r"\bUni\s?Format\b", re.I)),
    ("IS1200", re.compile(r"\bIS\s?:?\s?1200\b")),
    ("CPWD", re.compile(r"\bCPWD\b|\bDSR\s?(?:19|20)\d\d\b|Delhi Schedule of Rates", re.I)),
    ("ARM4", re.compile(r"\bARM\s?4\b|Agreed Rules of Measurement", re.I)),
    ("ASMM", re.compile(r"\bASMM\b|Australian Standard Method of Measurement", re.I)),
    ("ASAQS", re.compile(r"\bASAQS\b|Standard System of Measuring Building Work", re.I)),
    ("HKSMM4", re.compile(r"\bHKSMM\s?4?\b|Hong Kong Standard Method of Measurement", re.I)),
    ("QCS", re.compile(r"\bQCS\s?(?:20\d\d)?\b|Qatar Construction Specification", re.I)),
    ("SMM2", re.compile(r"\bSMM\s?2\b|Malaysian Standard Method of Measurement", re.I)),
    ("DIN276", re.compile(r"\bDIN\s?276\b", re.I)),
    ("VOB", re.compile(r"\bVOB\s?/\s?[ABC]\b")),
    ("NPK", re.compile(r"\bNPK\b|Normpositionen", re.I)),
)
# Section and item-code shapes typical of each standard, used when the document doesn't name one.
_INFERRED: tuple[tuple[str, re.Pattern[str], int], ...] = (
    ("MasterFormat", re.compile(r"(?m)^\s*(?:DIVISION\s+(?:0[0-9]|[1-4][0-9])\b|\d{2} \d{2} \d{2}(?:\.\d{2})?\s+[A-Za-z])"), 3),
    ("SMM7", re.compile(r"(?m)^\s*(?:Work\s+Section\s+)?[A-Z]\d{2}[\s:]+[A-Z][A-Za-z ,/&-]{3,}$|\b[A-Z]\d{2}/\d{1,3}(?:\.\d)?\b"), 4),
    ("CESMM", re.compile(r"(?m)^\s*(?:CLASS|Class)\s+[A-Z]\s*[:.\-]\s*[A-Z]|\b[A-Z][1-8][1-8][1-8](?:\.\d+)?\b"), 3),
    ("NRM2", re.compile(r"(?m)^\s*(?:WORK\s+SECTION|Work section)\s+\d{1,2}\b|^\s*\d{1,2}\s+(?:Off-site manufactured materials|Demolitions|Groundwork|In-situ concrete works|Masonry|Structural metalwork|Waterproofing|Proprietary linings|Windows, screens and lights)\b"), 2),
    ("NRM1", re.compile(r"(?m)^\s*(?:Group element|Element)\s+\d\b|^\s*\d\.\d\s+(?:Substructure|Frame|Upper floors|Roof|Stairs and ramps|External walls)\b"), 2),
    ("POMI", re.compile(r"(?m)^\s*SECTION\s+[A-Z]\s*[:.\-]\s*(?:GENERAL REQUIREMENTS|SITE WORK|CONCRETE WORK|MASONRY|METALWORK|WOODWORK|THERMAL AND MOISTURE PROTECTION|DOORS AND WINDOWS|FINISHES|MECHANICAL|ELECTRICAL)", re.I), 2),
)


def detect_standards(text: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for code, rx in _STATED:
        m = rx.search(text)
        if m:
            found.append({"code": code, "name": STANDARDS[code], "how": "named in the document",
                          "evidence": m.group(0).strip()[:60]})
            seen.add(code)
    for code, rx, minimum in _INFERRED:
        if code in seen:
            continue
        hits = rx.findall(text)
        if len(hits) >= minimum:
            sample = hits[0] if isinstance(hits[0], str) else next(h for h in hits[0] if h)
            found.append({"code": code, "name": STANDARDS[code], "how": "inferred from section and item codes",
                          "evidence": sample.strip()[:60], "matches": len(hits)})
    return found


# ---------------------------------------------------------------------------
# Tax checks
# ---------------------------------------------------------------------------
_PRINTED_RATE = re.compile(
    r"(?:\bVAT|\bGST|\bHST|\bTax|\bTVA|\bIVA|\bMwSt\.?|\bUSt\.?|\bBTW|\bMoms|\bMVA|\bALV|\bDPH|\bKDV|\bPPN|\bSST|\bIGST|\bCGST|\bSGST|ضريبة القيمة المضافة)"
    r"\s*(?:\(|@|at|à|al|zu|of)?\s*(\d{1,2}(?:[.,]\d{1,2})?)\s*%",
    re.I,
)


def printed_tax_rates(text: str) -> list[Decimal]:
    rates: list[Decimal] = []
    for raw in _PRINTED_RATE.findall(text):
        value = Decimal(raw.replace(",", "."))
        if Decimal("0") < value <= Decimal("40") and value not in rates:
            rates.append(value)
    return rates


def _q(v: Decimal) -> float:
    return float(v.quantize(Decimal("0.01")))


def _taxes(schema: str, doc: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    keys = {"boq": ("stated_subtotal", "stated_vat"), "invoice": ("subtotal", "vat_total"), "quote": ("subtotal", "tax")}.get(schema)
    if not keys:
        return None, None
    net, tax = doc.get(keys[0]), doc.get(keys[1])
    return _dec(net), _dec(tax)


def _dec(v: Any) -> Decimal | None:
    if isinstance(v, bool) or not isinstance(v, (int, float, str, Decimal)):
        return None
    try:
        return Decimal(str(v))
    except ArithmeticError:
        return None


def _line_taxes(schema: str, document: dict[str, Any]) -> list[tuple[Decimal, Decimal]]:
    """(net amount, rate %) for invoice lines that print their own VAT rate."""
    if schema != "invoice":
        return []
    out = []
    for item in document.get("line_items") or []:
        rate = _dec(item.get("vat_rate"))
        net = _dec(item.get("net_amount"))
        if net is None:
            qty, price = _dec(item.get("qty")), _dec(item.get("unit_price"))
            net = qty * price if qty is not None and price is not None else None
        if rate is not None and net is not None:
            out.append((net, rate))
    return out if len({r for _, r in out}) > 1 else []


def close(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) <= Decimal("0.1")


def tax_check(country: Country | None, schema: str, document: dict[str, Any], text: str) -> tuple[dict[str, Any], list[str]]:
    printed = printed_tax_rates(text)
    # In India, CGST + SGST are each half of the GST rate: "CGST 9% + SGST 9%" is 18%.
    if country and country.code == "IN" and re.search(r"\bCGST\b", text, re.I) and re.search(r"\b[SU]TGST\b|\bSGST\b", text, re.I):
        halves = [r for r in printed if r * 2 in country.known_rates()]
        printed = sorted({*(r * 2 for r in halves), *(r for r in printed if r not in halves)})
    info: dict[str, Any] = {"printed_rates": [float(r) for r in printed]}
    if country:
        info.update(name=country.tax_name, standard_rate=float(country.standard_rate) if country.standard_rate is not None else None,
                    other_rates=[float(r) for r in country.other_rates], rates_as_of=RATES_AS_OF)
    warnings: list[str] = []
    net, tax = _taxes(schema, document)
    if net is None or tax is None or net <= 0 or tax < 0:
        return info, warnings
    tax_word = (country.tax_name if country and country.tax_name else "VAT")
    lines = _line_taxes(schema, document)
    if lines:
        # Mixed-rate invoice: check the VAT total against the lines, and each line's rate on its own.
        rates = sorted({r for _, r in lines})
        info["line_rates"] = [float(r) for r in rates]
        expected = sum((n * r / 100 for n, r in lines), Decimal("0"))
        if abs(expected - tax) > max(Decimal("0.05"), abs(tax) * Decimal("0.005")):
            warnings.append(f"the {tax_word} on the lines adds up to {_q(expected)}, but the document's {tax_word} total is {_q(tax)}")
        if country and country.known_rates():
            odd = [r for r in rates if r != 0 and not any(close(r, k) for k in country.known_rates())]
            for r in odd:
                warnings.append(f"a line charges {_q(r)}% {tax_word}; the standard rate in {country.name} is {country.standard_rate}%")
        return info, warnings
    implied = tax / net * 100
    info["implied_rate"] = _q(implied)
    if printed and len(printed) == 1 and not close(implied, printed[0]):
        warnings.append(f"the {tax_word} line is {_q(implied)}% of the subtotal, but the document says {printed[0]}%")
    if not country:
        return info, warnings
    if country.standard_rate is None and not country.other_rates and tax > 0:
        warnings.append(f"{country.name} had no national VAT as of {RATES_AS_OF}, but the document charges {_q(implied)}% tax; check what it is")
        return info, warnings
    known = country.known_rates()
    charged = printed[0] if len(printed) == 1 and close(implied, printed[0]) else implied
    if known and not any(close(charged, r) for r in known) and tax > 0:
        std = f"{country.standard_rate}%" if country.standard_rate is not None else "varies"
        warnings.append(f"the document charges {_q(charged)}% {tax_word}; the standard rate in {country.name} is {std}")
    return info, warnings


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def describe_region(text: str, schema: str, document: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Region facts for a parsed document plus any warnings from the tax check."""
    currency = document.get("currency") if isinstance(document.get("currency"), str) else None
    code, evidence = detect_country(text, currency)
    country = COUNTRIES.get(code) if code else None
    if not currency and country:
        currency = country.currency
    items = document.get({"boq": "items", "invoice": "line_items", "quote": "items"}.get(schema, ""), []) or []
    units = [i.get("unit") for i in items if isinstance(i, dict)]
    style = detect_number_style(text)
    region: dict[str, Any] = {
        "country": code,
        "country_name": country.name if country else None,
        "country_evidence": evidence[:4],
        "currency": currency,
        "currency_decimals": currency_decimals(currency) if currency else None,
        "number_format": NUMBER_STYLES.get(style or "") or None,
        "measurement_system": measurement_system(units),
    }
    warnings: list[str] = []
    if schema != "spec_sheet":
        region["tax"], warnings = tax_check(country, schema, document, text)
    if schema == "boq":
        region["measurement_standards"] = detect_standards(text)
    return {k: v for k, v in region.items() if v not in (None, [], {})}, warnings
