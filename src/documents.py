"""Document intake: base64 / URL / upload -> PDF bytes, with SSRF protection and size limits.

Parsing accepts pictures, Excel, Word and CSV too: ``as_pdf`` converts them (see ``src.convert``).
Drawing tools stay PDF-only, because a takeoff needs the vectors a CAD export carries."""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import re
import socket
from urllib.parse import unquote, urlparse

import httpx

from src.config import Settings
from src.convert import ACCEPTED, sniff, to_pdf
from src.errors import AgentError


async def as_pdf(raw: bytes, filename: str | None = None, content_type: str | None = None) -> bytes:
    """PDF bytes for any accepted file; conversion runs off the event loop."""
    if raw.lstrip()[:5].startswith(b"%PDF"):
        return raw
    return await asyncio.to_thread(to_pdf, raw, filename, content_type)


def decode_base64_pdf(data: str, settings: Settings) -> bytes:
    text = data.strip()
    if text.startswith("data:"):
        text = text.split(",", 1)[-1]
    text = re.sub(r"\s+", "", text)
    try:
        raw = base64.b64decode(text + "=" * (-len(text) % 4), validate=False)
    except (binascii.Error, ValueError) as exc:
        raise AgentError("invalid_base64", "pdf_base64 is not valid base64.",
                         "Base64-encode the raw PDF bytes once (standard alphabet); do not send a file path.") from exc
    check_size(raw, settings)
    return raw


def check_size(raw: bytes, settings: Settings) -> None:
    limit = settings.max_upload_mb * 1024 * 1024
    if len(raw) > limit:
        raise AgentError("file_too_large", f"Document is {len(raw) / 1e6:.1f} MB; the limit is {settings.max_upload_mb} MB.",
                         "Split the PDF or compress images before sending.")


async def _assert_public_host(host: str, settings: Settings) -> None:
    if settings.allow_private_urls:
        return
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except socket.gaierror as exc:
        raise AgentError("url_fetch_failed", f"Cannot resolve host '{host}'.",
                         "Check the URL spelling; it must be publicly reachable.") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise AgentError("url_forbidden", f"Host '{host}' resolves to a non-public address.",
                             "Upload the file directly (pdf_base64 or multipart) instead of an internal URL.")


async def fetch_pdf(url: str, settings: Settings, client: httpx.AsyncClient | None = None,
                    convert: bool = False) -> bytes:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise AgentError("invalid_url", f"'{url[:200]}' is not an absolute http(s) URL.",
                         "Pass a direct https:// link to the PDF file, e.g. https://example.com/boq.pdf.")
    await _assert_public_host(parsed.hostname, settings)
    limit = settings.max_upload_mb * 1024 * 1024
    owns = client is None
    client = client or httpx.AsyncClient(follow_redirects=True, timeout=settings.url_fetch_timeout_s,
                                         headers={"User-Agent": "StructuraMCP/1.0 (+document-fetch)"})
    try:
        async with client.stream("GET", url) as resp:
            if resp.status_code >= 400:
                raise AgentError("url_fetch_failed", f"Fetching the URL returned HTTP {resp.status_code}.",
                                 "Use a public, non-expiring link (signed URLs may have expired) or upload the bytes.",
                                 upstream_status=resp.status_code)
            final_host = resp.url.host
            if final_host and final_host != parsed.hostname:
                await _assert_public_host(final_host, settings)
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    raise AgentError("file_too_large", f"Remote file exceeds {settings.max_upload_mb} MB.",
                                     "Split the PDF before sending.")
                chunks.append(chunk)
            content_type = resp.headers.get("content-type", "")
    except httpx.HTTPError as exc:
        raise AgentError("url_fetch_failed", f"Could not download the URL: {exc.__class__.__name__}.",
                         "Retry, or upload the PDF bytes directly.") from exc
    finally:
        if owns:
            await client.aclose()
    data = b"".join(chunks)
    if convert and not data.lstrip()[:5].startswith(b"%PDF"):
        name = unquote(parsed.path.rsplit("/", 1)[-1]) or None
        if sniff(data, name, content_type) == "unknown":
            raise AgentError("url_not_pdf", f"The URL returned '{content_type or 'unknown'}' content, not a file we can read.",
                             f"Link directly to the file ({ACCEPTED}), not a viewer/share page or a login redirect.",
                             content_type=content_type)
        return await as_pdf(data, name, content_type)
    if not data.lstrip()[:5].startswith(b"%PDF"):
        raise AgentError("url_not_pdf", f"The URL returned '{content_type or 'unknown'}' content, not a PDF.",
                         "Link directly to the .pdf file (not a viewer/share page or a login redirect).",
                         content_type=content_type)
    return data
