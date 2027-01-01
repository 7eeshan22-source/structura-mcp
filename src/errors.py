"""Actionable, machine-readable errors.

Every failure an agent can fix itself is returned as::

    {"error": {"code": "...", "message": "...", "hint": "...", "retryable": false,
               "docs": "<base>/llms.txt#errors", ...extra}}

``code`` values are stable and documented in public/llms.txt so calling agents can
branch on them (e.g. fix the schema name, re-encode the PDF, or pay and retry).
"""

from __future__ import annotations

import difflib
from typing import Any

from src.billing.metering import BillingError
from src.extractors.deterministic import ExtractionError
from src.schemas import SCHEMA_ALIASES, SCHEMAS

RETRYABLE = {"rate_limited", "upstream_unavailable", "busy", "url_fetch_failed"}
STATUS = {
    "unsupported_schema": 422, "invalid_pdf": 422, "corrupt_pdf": 422, "encrypted_pdf": 422,
    "empty_document": 422, "too_many_pages": 413, "file_too_large": 413, "invalid_base64": 422,
    "missing_document": 422, "ambiguous_document": 422, "invalid_url": 422, "url_forbidden": 422,
    "url_not_pdf": 422, "url_fetch_failed": 502, "invalid_request": 422, "not_found": 404,
}


class AgentError(Exception):
    def __init__(self, code: str, message: str, hint: str = "", status: int | None = None, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.status = status or STATUS.get(code, 400)
        self.extra = extra


def from_exception(exc: Exception) -> AgentError:
    if isinstance(exc, AgentError):
        return exc
    if isinstance(exc, ExtractionError):
        extra: dict[str, Any] = {}
        if exc.code == "unsupported_schema":
            extra = schema_suggestion(str(exc.message).split("'")[1] if "'" in exc.message else "")
        return AgentError(exc.code, exc.message, exc.hint, **extra)
    if isinstance(exc, BillingError):
        return AgentError(exc.code, exc.message, exc.hint, status=exc.status_code, **exc.extra)
    return AgentError("internal_error", "Unexpected server error.", "Retry once; if it persists, report the request id.",
                      status=500)


def schema_suggestion(name: str) -> dict[str, Any]:
    names = sorted(SCHEMAS)
    query = name.strip().lower().replace("-", "_").replace(" ", "_")
    candidates = names + list(SCHEMA_ALIASES)
    close = difflib.get_close_matches(query, candidates, n=1, cutoff=0.4)
    suggestion = SCHEMA_ALIASES.get(close[0], close[0]) if close else None
    return {"valid_schemas": names, **({"did_you_mean": suggestion} if suggestion else {})}


def payload(err: AgentError, base_url: str = "") -> dict[str, Any]:
    body: dict[str, Any] = {
        "code": err.code,
        "message": err.message,
        "hint": err.hint,
        "retryable": err.code in RETRYABLE or err.status >= 500,
        "docs": f"{base_url.rstrip('/')}/llms.txt#errors" if base_url else "/llms.txt#errors",
    }
    body.update(err.extra)
    return {"error": body}
