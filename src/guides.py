"""Plain-language pages for people searching for a job this service does: templates, checks, conversions.

The words live in public/guides.json. The look comes from the Bill of Quantities guide page, so there is one
style to keep. Each page has its own title, description, canonical address and questions for search engines.
"""

from __future__ import annotations

import json
from datetime import date
from functools import cache
from html import escape
from pathlib import Path
from typing import Any

PUBLIC = Path(__file__).resolve().parent.parent / "public"
FILES = ("bill-of-quantities-template.xlsx", "supplier-quote-comparison-template.xlsx")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@cache
def guides() -> dict[str, dict[str, Any]]:
    return {g["path"]: g for g in json.loads((PUBLIC / "guides.json").read_text(encoding="utf-8"))}


@cache
def _style() -> str:
    page = (PUBLIC / "boq-pdf-to-excel.html").read_text(encoding="utf-8")
    return page[page.index('<meta name="theme-color"'):page.index("</style>") + len("</style>")]


def see_also(path: str = "") -> str:
    links = [("/boq-pdf-to-excel", "Bill of Quantities PDF to Excel")]
    links += [(g["path"], g["h1"]) for g in guides().values()]
    return " · ".join(f'<a href="{p}">{escape(t)}</a>' for p, t in links if p != path)


@cache
def guide_html(path: str) -> str:
    """The page with the usual {PLACEHOLDERS} left in, to be filled the same way as the other pages."""
    g = guides()[path]
    title, desc = escape(g["title"]), escape(g["desc"])
    faq = {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in g["faq"]]}
    crumbs = {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": 1, "name": "StructuraMCP", "item": "{BASE_URL}/"},
        {"@type": "ListItem", "position": 2, "name": g["h1"], "item": "{BASE_URL}" + path}]}
    tool = (PUBLIC / g["tool"]).read_text(encoding="utf-8") if g.get("tool") else ""
    day = date.fromisoformat(g["updated"])
    questions = "".join(f"<dt>{escape(q)}</dt><dd>{escape(a)}</dd>" for q, a in g["faq"])
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} | StructuraMCP</title>
<meta name="description" content="{desc}">
<link rel="canonical" href="{{BASE_URL}}{path}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="StructuraMCP">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc}">
<meta property="og:url" content="{{BASE_URL}}{path}">
<meta property="og:image" content="{{BASE_URL}}/share.png">
<meta name="twitter:card" content="summary_large_image">
{_style()}
<script type="application/ld+json">{json.dumps(faq, ensure_ascii=False)}</script>
<script type="application/ld+json">{json.dumps(crumbs, ensure_ascii=False)}</script>
</head>
<body>
<header class="top"><div class="in">
  <a class="brand" href="/"><b></b>StructuraMCP</a>
  <nav aria-label="Site"><a href="/app">App</a><a href="/#pricing">Pricing</a><a class="go" href="/app">Read a file free</a></nav>
</div></header>
<main class="trust">
  <h1>{escape(g["h1"])}</h1>
  <p class="muted">{g["intro"]}</p>
  {tool}
  <p class="cta">{g["cta"]}</p>
  {g["body"]}
  <h2>Questions</h2>
  <dl>{questions}</dl>
  <div class="endcta"><h2>Skip the typing</h2><p>Drop in the PDF and get the table, with every sum checked. Three files a day without signing up.</p>
  <a href="/app">Read my file free</a></div>
  <h2>More free help</h2>
  <p>{see_also(path)}</p>
  <footer>Updated <time datetime="{g["updated"]}">{day.day} {day:%B %Y}</time>. Read <a href="/trust">how we handle your files</a>, or go back to the <a href="/">home page</a>.</footer>
</main>
</body>
</html>
"""
