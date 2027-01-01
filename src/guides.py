"""Plain-language pages for people searching for a job this service does: templates, checks, conversions.

The words live in public/guides.json, the look in public/site.css, and the pieces that pages share (menu, foot,
free tools) in public/parts. Each page has its own title, description, canonical address and questions for
search engines.
"""

from __future__ import annotations

import json
import re
from datetime import date
from functools import cache
from hashlib import sha256
from html import escape
from pathlib import Path
from typing import Any

PUBLIC = Path(__file__).resolve().parent.parent / "public"
FILES = ("bill-of-quantities-template.xlsx", "supplier-quote-comparison-template.xlsx")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


ASSETS = {"site.css": "text/css", "tools.js": "text/javascript", "menu.js": "text/javascript"}


@cache
def asset_url(name: str) -> str:
    """The address changes when the file does, so browsers can keep it for a year."""
    return f"/{name}?v={sha256((PUBLIC / name).read_bytes()).hexdigest()[:10]}"


@cache
def _part(name: str) -> str:
    return (PUBLIC / "parts" / f"{name}.html").read_text(encoding="utf-8")


def assemble(text: str) -> str:
    """Put the shared pieces and the addresses of the style sheet and scripts into a page."""
    text = re.sub(r"\{PART:([a-z]+)\}", lambda m: _part(m[1]), text)
    return re.sub(r"\{ASSET:([a-z.]+)\}", lambda m: asset_url(m[1]), text)


@cache
def guides() -> dict[str, dict[str, Any]]:
    return {g["path"]: g for g in json.loads((PUBLIC / "guides.json").read_text(encoding="utf-8"))}


def see_also(path: str = "") -> str:
    return "".join(f'<li><a href="{g["path"]}">{escape(g["h1"])}</a></li>' for g in guides().values() if g["path"] != path)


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
    name = g.get("tool")
    frame = "tool" if name == "bill" else "tool sheetbox"   # the bill checker brings its own sheet
    tool = f'<div class="{frame}">{{PART:{name}}}</div>' if name else ""
    wide = " wide" if name else ""
    scripts = "".join(f'<script src="{{ASSET:{f}}}" defer></script>' for f in ("menu.js", *(["tools.js"] if name else [])))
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
<meta name="theme-color" content="#dcead9">
{{PART:fonts}}{scripts}
<script type="application/ld+json">{json.dumps(faq, ensure_ascii=False)}</script>
<script type="application/ld+json">{json.dumps(crumbs, ensure_ascii=False)}</script>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
{{PART:nav}}<div class="doc"><main class="trust{wide}" id="main" tabindex="-1">
  <h1>{escape(g["h1"])}</h1>
  <p class="muted">{g["intro"]}</p>
  {tool}
  <p class="cta">{g["cta"]}</p>
  <div class="paper sheetbox">
  {g["body"]}
  <h2>Questions</h2>
  <dl>{questions}</dl>
  </div>
  <div class="endcta"><h2>Skip the typing</h2><p>Drop in the PDF and get the table, with every sum checked. Three files a day without signing up.</p>
  <a href="/app">Read my file free</a></div>
  <h2>More free help</h2>
  <ul class="guides">{see_also(path)}</ul>
  <p class="updated">Updated <time datetime="{g["updated"]}">{day.day} {day:%B %Y}</time></p>
</main></div>
{{PART:foot}}</body>
</html>
"""
