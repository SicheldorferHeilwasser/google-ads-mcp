# Copyright 2026 Google LLC.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Company-account authorization around FastMCP's existing Google OAuth flow.

OAuthProxy exposes token_verifier injection and an upstream client factory;
GoogleProvider's convenience constructor does not expose verifier injection.
Use the same proxy, Google verifier, endpoints and defaults, adding account
checks before token responses are stored and whenever an MCP token is loaded.
No JWT, key derivation or storage schema is replaced.
"""

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, field
import os
import re
import time
from typing import Any, Mapping

import httpx2
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.server.auth.providers.google import GoogleTokenVerifier
from mcp.server.auth.provider import TokenError

_EMAILS = "GOOGLE_ADS_MCP_ALLOWED_EMAILS"
_SUBJECTS = "GOOGLE_ADS_MCP_ALLOWED_SUBJECTS"
_DENIED = "Google account authorization failed."
_IDENTITY_UNAVAILABLE = "Google identity verification unavailable."
_IDENTITY_TIMEOUT_SECONDS = 20


class _AccountDenied(TokenError):
    """OAuth-compatible error allowing normal Python traceback management.

    MCP 2's frozen TokenError dataclass prevents contextlib from setting
    __traceback__ on the exact base type. A subclass preserves token endpoint
    handling while allowing async context managers to propagate this denial.
    """


# Google account email matching is case-insensitive, with no alias expansion,
# wildcard matching, Gmail dot removal, or stripping of plus-address suffixes.
_LOCAL_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'+/=?^_`{|}~+-]+\Z")
_DOMAIN_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")


def _email(value: Any) -> str:
    if not isinstance(value, str) or not value.isascii() or len(value) > 254:
        raise ValueError(_DENIED)
    if value.count("@") != 1:
        raise ValueError(_DENIED)
    local, domain = value.split("@")
    if (
        not 1 <= len(local) <= 64
        or not _LOCAL_EMAIL.fullmatch(local)
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or "." not in domain
        or not all(
            _DOMAIN_LABEL.fullmatch(label) for label in domain.split(".")
        )
    ):
        raise ValueError(_DENIED)
    return value.lower()


def _subject(value: Any) -> str:
    # Google's sub is an opaque, case-sensitive ASCII identifier, not a client
    # ID or customer ID. Do not coerce numeric claims or accept CSV delimiters.
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 255
        or not value.isascii()
        or any(
            ord(char) < 33 or ord(char) > 126 or char in ",*" for char in value
        )
    ):
        raise ValueError(_DENIED)
    return value


def _verified(value: Any) -> bool:
    return value is True or type(value) is str and value == "true"


class _GoogleIdentityResponses:
    """Capture Google's responses for one verification, never client claims.

    The stock verifier merges tokeninfo/userinfo fields using `or`, which can
    hide an explicit false verification flag or combine different emails.
    Check original responses after stock audience/scope/token validation.
    """

    def __init__(self, client):
        self.client = client
        self.tokeninfo = {}
        self.userinfo = {}
        self.failed = False

    async def get(self, url, **kwargs):
        try:
            response = await self.client.get(url, **kwargs)
            if response.status_code != 200:
                self.failed = True
                return response
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError(_IDENTITY_UNAVAILABLE)
            if str(url) == "https://oauth2.googleapis.com/tokeninfo":
                self.tokeninfo = data
            elif str(url) == "https://www.googleapis.com/oauth2/v2/userinfo":
                self.userinfo = data
            return response
        except Exception:
            # The stock verifier logs exception messages. Do not pass through
            # transport/body errors that could contain credentials or identity.
            self.failed = True
            raise ValueError(_IDENTITY_UNAVAILABLE) from None

    def consistent(self, token: AccessToken) -> bool:
        # Google's profile lookup is optional to the stock verifier. Account
        # authorization deliberately denies failures of either identity call.
        if self.failed:
            return False
        try:
            info, user = self.tokeninfo, self.userinfo
            subject = _subject(token.claims.get("sub"))
            if info.get("sub") != subject:
                return False
            email = _email(
                info["email"] if "email" in info else user.get("email")
            )
            if "email_verified" in info and not _verified(
                info["email_verified"]
            ):
                return False
            if "email" not in info or "email_verified" not in info:
                if user.get("id") != subject or not _verified(
                    user.get("verified_email")
                ):
                    return False
            if "id" in user and user["id"] != subject:
                return False
            if "email" in user and _email(user["email"]) != email:
                return False
            if "verified_email" in user and not _verified(
                user["verified_email"]
            ):
                return False
            return _email(token.claims.get("email")) == email
        except (ValueError, AttributeError, TypeError):
            return False


@dataclass(frozen=True)
class GoogleAccountPolicy:
    """Immutable allowlists. Both configured lists must match (AND semantics)."""

    emails: frozenset[str] = field(repr=False)
    subjects: frozenset[str] = field(repr=False)

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None
    ) -> "GoogleAccountPolicy":
        env = os.environ if environ is None else environ

        def parse(name, normalize):
            raw = env.get(name)
            if raw is None:
                return frozenset()
            try:
                entries = raw.split(",")
                # An explicitly empty/malformed list must never weaken another
                # configured restriction. Unset an unused variable entirely.
                return frozenset(normalize(entry.strip()) for entry in entries)
            except (ValueError, AttributeError, TypeError):
                raise ValueError(
                    f"Invalid or empty {name} configuration."
                ) from None

        emails = parse(_EMAILS, _email)
        subjects = parse(_SUBJECTS, _subject)
        if not emails and not subjects:
            raise ValueError(f"Remote OAuth requires {_EMAILS} or {_SUBJECTS}.")
        return cls(emails=emails, subjects=subjects)

    def permits(self, token: AccessToken) -> bool:
        """Check only an AccessToken supplied by Google's validated verifier.

        Email, verified-email and subject are required even with only one list.
        Google tokeninfo may encode verified-email as the literal string 'true'.
        Missing expiry and permissive truthiness (e.g. 'false' or 1) are rejected.
        """
        try:
            claims = token.claims
            email = _email(claims.get("email"))
            subject = _subject(claims.get("sub"))
            verified = claims.get("email_verified")
            return bool(
                (self.emails or self.subjects)
                and _verified(verified)
                and token.subject == subject
                and type(token.expires_at) is int
                and token.expires_at > time.time()
                and (not self.emails or email in self.emails)
                and (not self.subjects or subject in self.subjects)
            )
        except (ValueError, AttributeError, TypeError):
            return False


class _AccountVerifier(TokenVerifier):
    """Keep Google's audience/scope/token checks and add the account policy."""

    def __init__(
        self,
        google: GoogleTokenVerifier,
        policy: GoogleAccountPolicy,
        http_client=None,
    ):
        super().__init__(required_scopes=google.required_scopes)
        self.google = google
        self.policy = policy
        self.http_client = http_client

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            # Bound the complete check as well as individual HTTP operations.
            # Do not cache authorization or retry Google errors inside it.
            async with asyncio.timeout(_IDENTITY_TIMEOUT_SECONDS):
                async with (
                    nullcontext(self.http_client)
                    if self.http_client is not None
                    else httpx2.AsyncClient(timeout=10)
                ) as client:
                    responses = _GoogleIdentityResponses(client)
                    google = GoogleTokenVerifier(
                        audience=self.google.audience,
                        required_scopes=self.required_scopes,
                        http_client=responses,
                        cache_ttl_seconds=None,
                    )
                    validated = await google.verify_token(token)
                    return (
                        validated
                        if (
                            validated
                            and responses.consistent(validated)
                            and self.policy.permits(validated)
                        )
                        else None
                    )
        except TimeoutError:
            return None

    async def require_token_response(self, response: dict[str, Any]) -> None:
        token = response.get("access_token")
        if (
            not isinstance(token, str)
            or not token
            or not await self.verify_token(token)
        ):
            # No claims, addresses, tokens or policy contents in errors/logs.
            raise _AccountDenied("invalid_grant", _DENIED)


class _AuthorizedUpstreamClient:
    """Duck-typed client supported by OAuthProxy's documented factory hook."""

    def __init__(self, client, verifier: _AccountVerifier):
        self._delegate = client
        self._verifier = verifier

    def __getattr__(self, name):
        return getattr(self._delegate, name)

    async def fetch_token(self, *args, **kwargs):
        response = await self._delegate.fetch_token(*args, **kwargs)
        await self._verifier.require_token_response(response)
        return response

    async def refresh_token(self, *args, **kwargs):
        response = await self._delegate.refresh_token(*args, **kwargs)
        await self._verifier.require_token_response(response)
        return response

    async def aclose(self):
        await self._delegate.aclose()


class AuthorizedGoogleProvider(OAuthProxy):
    """Existing FastMCP Google OAuth proxy with mandatory account authorization.

    Preserve GoogleProvider defaults: offline consent, audience-pinned Google
    verification, PKCE, browser binding, DCR/CIMD, issuer, callback, JWTs and stores.
    The Google access token is still returned to server-side request context.
    """

    def __init__(
        self,
        *,
        policy: GoogleAccountPolicy,
        client_id: str,
        client_secret: str,
        base_url: str,
        required_scopes: list[str],
        client_storage=None,
        jwt_signing_key: str | bytes | None = None,
        http_client=None,
    ):
        if not policy.emails and not policy.subjects:
            raise ValueError("Remote OAuth requires a nonempty account policy.")
        self._account_verifier = _AccountVerifier(
            GoogleTokenVerifier(
                audience=client_id,
                required_scopes=required_scopes,
                cache_ttl_seconds=None,
                http_client=http_client,
            ),
            policy,
            http_client,
        )
        super().__init__(
            upstream_authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
            upstream_token_endpoint="https://oauth2.googleapis.com/token",
            upstream_client_id=client_id,
            upstream_client_secret=client_secret,
            token_verifier=self._account_verifier,
            base_url=base_url,
            issuer_url=base_url,
            client_storage=client_storage,
            jwt_signing_key=jwt_signing_key,
            extra_authorize_params={
                "access_type": "offline",
                "prompt": "consent",
            },
        )

    def _create_upstream_oauth_client(self):
        return _AuthorizedUpstreamClient(
            super()._create_upstream_oauth_client(), self._account_verifier
        )

    async def exchange_authorization_code(self, client, authorization_code):
        # A callback may have completed before this policy was deployed. The
        # stock claims-extraction hook runs AFTER storing its upstream token set;
        # a read-only check of the existing code record is necessary to reject
        # legacy/in-flight codes before consuming codes or persisting grants.
        # This is the sole storage-internal dependency; test it against both
        # supported FastMCP versions. Never change/delete a record on denial.
        code = await self._code_store.get(key=authorization_code.code)
        if (
            code is None
            or code.client_id != client.client_id
            or code.expires_at <= time.time()
        ):
            raise _AccountDenied("invalid_grant", _DENIED)
        await self._account_verifier.require_token_response(code.idp_tokens)
        if code.expires_at <= time.time():
            raise _AccountDenied("invalid_grant", _DENIED)
        return await super().exchange_authorization_code(
            client, authorization_code
        )
