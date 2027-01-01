"""Sign in with Google: check a Google ID token on the server before trusting the email in it.

The browser gets an ID token from Google Identity Services and posts it to ``POST /v1/keys/google``.
We ask Google's tokeninfo endpoint to validate the signature and expiry, then check that the token was
issued for *our* client id, by Google, for a verified email. Only then is the email used.

It is off unless ``GOOGLE_CLIENT_ID`` is set; the client id is public by design (it is in the page).
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from src.config import Settings
from src.errors import AgentError

logger = logging.getLogger(__name__)

TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}


class GoogleAuth:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.transport = transport

    @property
    def client_id(self) -> str:
        return (self.settings.google_client_id or "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self.client_id)

    def public_config(self) -> dict[str, Any]:
        return {"google": {"enabled": self.enabled, "client_id": self.client_id or None}}

    async def verified_email(self, id_token: str) -> str:
        if not self.enabled:
            raise AgentError("google_signin_disabled", "Sign in with Google is not set up on this server.",
                             "Use POST /v1/keys with your email instead.", status=503)
        if not id_token or len(id_token) > 4096:
            raise AgentError("invalid_google_token", "The Google sign-in token is missing.",
                             "Send JSON {\"credential\": \"<ID token from Google>\"}.", status=400)
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=10.0) as client:
                resp = await client.get(TOKENINFO_URL, params={"id_token": id_token})
        except httpx.HTTPError as exc:
            raise AgentError("google_unreachable", "Google could not be reached to check the sign-in.",
                             "Try again in a minute.", status=502) from exc
        claims: dict[str, Any] = {}
        try:
            claims = resp.json() if resp.status_code == 200 else {}
        except ValueError:
            claims = {}
        problem = self._problem(claims)
        if problem:
            logger.info("google sign-in rejected: %s", problem)
            raise AgentError("invalid_google_token", "Google sign-in could not be confirmed.",
                             "Sign in with Google again.", status=401)
        return str(claims["email"]).strip().lower()

    def _problem(self, claims: dict[str, Any]) -> str | None:
        if not claims:
            return "token rejected by Google"
        if claims.get("aud") != self.client_id:
            return "issued for another app"
        if claims.get("iss") not in ISSUERS:
            return "not issued by Google"
        try:
            if int(claims.get("exp", 0)) < time.time():
                return "expired"
        except (TypeError, ValueError):
            return "bad expiry"
        if str(claims.get("email_verified", "")).lower() != "true" or not claims.get("email"):
            return "email not verified"
        return None
