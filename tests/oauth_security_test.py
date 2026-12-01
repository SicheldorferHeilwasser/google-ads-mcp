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

"""OAuth authorization tests. All accounts, tokens and stores are synthetic."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.server.auth.oauth_proxy.models import ClientCode, OAuthTransaction
from fastmcp.server.auth.providers.google import GoogleProvider
import httpx2
from key_value.aio.stores.memory import MemoryStore
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull
from starlette.requests import Request

from ads_mcp.auth_storage import create_client_storage
from ads_mcp.audit import AuditMiddleware
from ads_mcp.oauth_security import AuthorizedGoogleProvider, GoogleAccountPolicy
import ads_mcp.utils as utils

EMAILS = "GOOGLE_ADS_MCP_ALLOWED_EMAILS"
SUBJECTS = "GOOGLE_ADS_MCP_ALLOWED_SUBJECTS"
CLIENT_ID = "synthetic-oauth-application"
BASE_URL = "https://server.example"
SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/adwords",
]
POLICY_ENV = {EMAILS: "approved@example.com", SUBJECTS: "synthetic-subject-a"}


def identity(
    email="approved@example.com", subject="synthetic-subject-a", **changes
):
    return {
        "aud": CLIENT_ID,
        "sub": subject,
        "email": email,
        "email_verified": True,
        "scope": " ".join(SCOPES),
        "expires_in": 3600,
        **changes,
    }


class TestAccountPolicy(unittest.TestCase):
    def token(self, **changes):
        claims = identity(**changes)
        return AccessToken(
            token="synthetic-access-token",
            client_id="untrusted-client-identifier",
            subject=claims["sub"],
            claims=claims,
            scopes=SCOPES,
            expires_at=int(time.time()) + 3600,
        )

    def test_csv_normalization_and_and_semantics(self):
        policy = GoogleAccountPolicy.from_env(
            {
                EMAILS: " Approved@Example.COM , second@example.com ",
                SUBJECTS: " synthetic-subject-a , synthetic-subject-b ",
            }
        )
        self.assertTrue(policy.permits(self.token()))
        self.assertTrue(
            policy.permits(self.token(email="APPROVED@EXAMPLE.COM"))
        )
        self.assertTrue(
            policy.permits(
                self.token(
                    email="second@example.com", subject="synthetic-subject-b"
                )
            )
        )
        self.assertFalse(
            policy.permits(self.token(email="outside@example.com"))
        )
        self.assertFalse(
            policy.permits(self.token(subject="incorrect-subject"))
        )
        self.assertFalse(
            policy.permits(self.token(subject="SYNTHETIC-SUBJECT-A"))
        )
        self.assertFalse(
            policy.permits(self.token(email="approved+alias@example.com"))
        )
        self.assertFalse(
            policy.permits(self.token(email="app.roved@example.com"))
        )

    def test_either_list_may_be_used_but_identity_is_always_required(self):
        for env in (
            {EMAILS: "approved@example.com"},
            {SUBJECTS: "synthetic-subject-a"},
        ):
            policy = GoogleAccountPolicy.from_env(env)
            self.assertTrue(policy.permits(self.token()))
            for key in ("email", "sub", "email_verified"):
                token = self.token()
                del token.claims[key]
                self.assertFalse(policy.permits(token))

    def test_empty_or_invalid_policy_fails_closed_without_echoing_values(self):
        cases = [
            {},
            {EMAILS: ""},
            {SUBJECTS: " "},
            {EMAILS: ","},
            {EMAILS: "approved@example.com,"},
            {EMAILS: "approved@example.com", SUBJECTS: ""},
            {EMAILS: "invalid-private-value"},
            {EMAILS: "*@example.com"},
            {EMAILS: "a@bad..example.com"},
            {EMAILS: "a..b@example.com"},
            {EMAILS: "a@example.com\nforged-header"},
            {SUBJECTS: "*"},
            {SUBJECTS: "subject with space"},
            {SUBJECTS: "x" * 256},
        ]
        for env in cases:
            with self.subTest(env=env), self.assertRaises(ValueError) as raised:
                GoogleAccountPolicy.from_env(env)
            self.assertNotIn("invalid-private-value", str(raised.exception))

    def test_unverified_missing_and_invalid_identity_is_denied(self):
        policy = GoogleAccountPolicy.from_env(POLICY_ENV)
        for verified in (False, None, "false", "FALSE", "True", 1, 0, "1", []):
            self.assertFalse(
                policy.permits(self.token(email_verified=verified))
            )
        self.assertTrue(policy.permits(self.token(email_verified="true")))
        for email in (None, "", "bad", " approved@example.com", "a@bad..com"):
            self.assertFalse(policy.permits(self.token(email=email)))
        token = self.token()
        for sub in (None, "", 42, "x\n", "x" * 256):
            token.claims["sub"] = sub
            self.assertFalse(policy.permits(token))
        token = self.token()
        token.subject = "mismatched-subject"
        self.assertFalse(policy.permits(token))
        for expiry in (None, 0, int(time.time()) - 1):
            token = self.token()
            token.expires_at = expiry
            self.assertFalse(policy.permits(token))

    def test_policy_repr_does_not_expose_configuration(self):
        policy = GoogleAccountPolicy.from_env(POLICY_ENV)
        self.assertNotIn("approved@example.com", repr(policy))
        self.assertNotIn("synthetic-subject-a", repr(policy))

    def test_remote_startup_rejects_missing_policy_and_partial_credentials(
        self,
    ):
        for extra in (
            {},
            {EMAILS: ""},
            {"GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET": ""},
        ):
            env = {
                "PATH": os.defpath,
                "PYTHONDONTWRITEBYTECODE": "1",
                "GOOGLE_ADS_MCP_OAUTH_CLIENT_ID": CLIENT_ID,
                "GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET": "synthetic-secret",
                **extra,
            }
            with self.subTest(extra=extra):
                result = subprocess.run(
                    [sys.executable, "-c", "import ads_mcp.coordinator"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertRegex(result.stderr, "Remote OAuth|ALLOWED_EMAILS")


class TestOAuthAuthorization(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.identities = {
            "google-a": identity(),
            "google-b": identity("outside@example.com", "synthetic-subject-b"),
        }
        self.userinfo = {}
        self.http = httpx2.AsyncClient(
            transport=httpx2.MockTransport(self.google_response)
        )
        self.addAsyncCleanup(self.http.aclose)
        self.store = MemoryStore()
        self.policy = GoogleAccountPolicy.from_env(POLICY_ENV)
        self.provider = self.make_provider()
        self.client = OAuthClientInformationFull(
            client_id="shared-mcp-client",
            redirect_uris=["https://client.example/callback"],
        )
        self.counter = 0
        self.upstream = MagicMock()
        self.upstream.fetch_token = AsyncMock(
            return_value=self.response("google-a")
        )
        self.upstream.refresh_token = AsyncMock(
            return_value=self.response("google-a")
        )
        self.upstream.aclose = AsyncMock()

    def google_response(self, request):
        marker = request.headers.get("Authorization", "").removeprefix(
            "Bearer "
        )
        if marker not in self.identities:
            return httpx2.Response(401, json={"error": "invalid_token"})
        return httpx2.Response(
            200,
            json=(
                self.identities[marker]
                if request.url.path.endswith("tokeninfo")
                else self.userinfo.get(marker, {})
            ),
        )

    def response(self, token):
        return {
            "access_token": token,
            "refresh_token": "synthetic-upstream-refresh",
            "scope": " ".join(SCOPES),
            "expires_in": 3600,
        }

    def make_provider(self, *, legacy=False, policy=None, store=None):
        options = dict(
            client_id=CLIENT_ID,
            client_secret="synthetic-secret-for-memory-tests",
            base_url=BASE_URL,
            required_scopes=SCOPES,
            client_storage=self.store if store is None else store,
            http_client=self.http,
            jwt_signing_key="synthetic-stable-signing-key-for-tests",
        )
        provider = (
            GoogleProvider(**options)
            if legacy
            else AuthorizedGoogleProvider(
                policy=self.policy if policy is None else policy, **options
            )
        )
        provider.set_mcp_path("/mcp")
        return provider

    async def stored_code(self, provider, token):
        self.counter += 1
        code = f"synthetic-code-{self.counter}"
        await provider._code_store.put(
            key=code,
            value=ClientCode(
                code=code,
                client_id=self.client.client_id,
                redirect_uri="https://client.example/callback",
                code_challenge="synthetic-challenge",
                code_challenge_method="S256",
                scopes=SCOPES,
                idp_tokens=self.response(token),
                expires_at=time.time() + 300,
                created_at=time.time(),
            ),
            ttl=300,
        )
        return await provider.load_authorization_code(self.client, code)

    async def issue(self, token="google-a", *, legacy=False, provider=None):
        provider = provider or (
            self.make_provider(legacy=True) if legacy else self.provider
        )
        code = await self.stored_code(provider, token)
        return await provider.exchange_authorization_code(self.client, code)

    def upstream_patch(self):
        # Patch the parent factory, so the real authorization wrapper is exercised.
        return patch.object(
            OAuthProxy,
            "_create_upstream_oauth_client",
            return_value=self.upstream,
        )

    async def callback(self, token, *, cookie=True):
        self.upstream.fetch_token.return_value = self.response(token)
        transaction = OAuthTransaction(
            txn_id="synthetic-transaction",
            client_id=self.client.client_id,
            client_redirect_uri="https://client.example/callback",
            client_state="synthetic-client-state",
            code_challenge="synthetic-challenge",
            code_challenge_method="S256",
            scopes=SCOPES,
            created_at=time.time(),
            consent_token="synthetic-browser-binding",
        )
        await self.provider._transaction_store.put(
            key=transaction.txn_id, value=transaction, ttl=300
        )
        headers = []
        if cookie:
            name = self.provider._consent_binding_cookie_name(
                transaction.txn_id
            )
            value = self.provider._sign_cookie(transaction.consent_token)
            headers.append((b"cookie", f"{name}={value}".encode()))
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "scheme": "https",
                "server": ("server.example", 443),
                "path": "/auth/callback",
                "query_string": urlencode(
                    {"code": "synthetic-idp-code", "state": transaction.txn_id}
                ).encode(),
                "headers": headers,
            }
        )
        with self.upstream_patch():
            return await self.provider._handle_idp_callback(request)

    async def test_authorized_callback_and_completion(self):
        response = await self.callback("google-a")
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlsplit(response.headers["location"]).query)
        code = await self.provider.load_authorization_code(
            self.client, query["code"][0]
        )
        grant = await self.provider.exchange_authorization_code(
            self.client, code
        )
        validated = await self.provider.load_access_token(grant.access_token)
        self.assertEqual(validated.subject, "synthetic-subject-a")
        self.assertEqual(validated.token, "google-a")
        self.assertNotEqual(grant.access_token, "google-a")
        self.assertNotEqual(grant.refresh_token, "synthetic-upstream-refresh")
        self.upstream.aclose.assert_awaited_once()

    async def test_unauthorized_callback_does_not_store_code_or_issue_grant(
        self,
    ):
        with patch.object(
            self.provider._code_store, "put", new_callable=AsyncMock
        ) as put:
            response = await self.callback("google-b")
        self.assertGreaterEqual(response.status_code, 400)
        self.assertNotIn("location", response.headers)
        put.assert_not_awaited()
        self.assertNotIn("outside@example.com", response.body.decode())
        self.assertNotIn("google-b", response.body.decode())

    async def test_browser_binding_remains_required(self):
        response = await self.callback("google-a", cookie=False)
        self.assertEqual(response.status_code, 403)
        self.upstream.fetch_token.assert_not_awaited()

    async def test_legacy_inflight_code_is_checked_before_any_grant_write(self):
        code = await self.stored_code(
            self.make_provider(legacy=True), "google-b"
        )
        with patch.object(
            self.provider._upstream_token_store, "put", new_callable=AsyncMock
        ) as put:
            with self.assertRaises(TokenError):
                await self.provider.exchange_authorization_code(
                    self.client, code
                )
        put.assert_not_awaited()
        self.assertIsNotNone(await self.provider._code_store.get(key=code.code))

    async def test_existing_authorized_grant_survives_without_migration(self):
        grant = await self.issue(legacy=True)
        before = await self.store.get(
            key=self.make_provider(legacy=True).jwt_issuer.verify_token(
                grant.access_token
            )["jti"],
            collection="mcp-jti-mappings",
        )
        validated = await self.provider.load_access_token(grant.access_token)
        self.assertEqual(validated.subject, "synthetic-subject-a")
        self.assertIsNotNone(before)
        self.assertEqual(
            before,
            await self.store.get(
                key=self.provider.jwt_issuer.verify_token(grant.access_token)[
                    "jti"
                ],
                collection="mcp-jti-mappings",
            ),
        )

    async def test_encrypted_legacy_store_remains_compatible(self):
        with patch.dict(
            os.environ,
            {
                "GOOGLE_ADS_MCP_STORAGE_TYPE": "memory",
                "GOOGLE_ADS_MCP_JWT_SIGNING_KEY": "synthetic-stable-signing-key-for-tests",
            },
            clear=True,
        ):
            self.store = create_client_storage()
        legacy = self.make_provider(legacy=True)
        grant = await self.issue(provider=legacy)
        hardened = self.make_provider()
        jti = hardened.jwt_issuer.verify_token(grant.access_token)["jti"]
        mapping = await hardened._jti_mapping_store.get(key=jti)
        raw = await self.store.key_value.get(
            key=mapping.upstream_token_id, collection="mcp-upstream-tokens"
        )
        self.assertNotIn("google-a", json.dumps(raw))
        self.assertNotIn("synthetic-upstream-refresh", json.dumps(raw))
        validated = await hardened.load_access_token(grant.access_token)
        self.assertEqual(validated.subject, "synthetic-subject-a")

    async def test_secret_derived_default_signing_key_is_unchanged(self):
        options = dict(
            client_id=CLIENT_ID,
            client_secret="synthetic-default-key-material",
            base_url=BASE_URL,
            required_scopes=SCOPES,
            client_storage=self.store,
            http_client=self.http,
        )
        legacy = GoogleProvider(**options)
        hardened = AuthorizedGoogleProvider(policy=self.policy, **options)
        legacy.set_mcp_path("/mcp")
        hardened.set_mcp_path("/mcp")
        grant = await self.issue(provider=legacy)
        self.assertEqual(legacy._jwt_signing_key, hardened._jwt_signing_key)
        validated = await hardened.load_access_token(grant.access_token)
        self.assertEqual(validated.subject, "synthetic-subject-a")

    async def test_existing_unauthorized_grant_is_denied_without_deletion(self):
        grant = await self.issue("google-b", legacy=True)
        jti = self.provider.jwt_issuer.verify_token(grant.access_token)["jti"]
        before = await self.provider._jti_mapping_store.get(key=jti)
        self.assertIsNone(
            await self.provider.load_access_token(grant.access_token)
        )
        self.assertEqual(
            before, await self.provider._jti_mapping_store.get(key=jti)
        )
        self.assertIsNotNone(
            await self.provider._upstream_token_store.get(
                key=before.upstream_token_id
            )
        )

    async def test_identity_failures_cannot_complete_oauth(self):
        cases = [
            {"email_verified": False},
            {"email_verified": "false"},
            {"email": None},
            {"sub": None},
            {"email_verified": None},
            {"sub": "incorrect-subject"},
            {"email": "outside@example.com"},
            {"aud": "different-oauth-app"},
            {"scope": "openid"},
            {"expires_in": 0},
            {"expires_in": "invalid"},
        ]
        for changes in cases:
            self.identities["google-a"] = identity(**changes)
            code = await self.stored_code(self.provider, "google-a")
            with self.subTest(changes=changes), self.assertRaises(TokenError):
                await self.provider.exchange_authorization_code(
                    self.client, code
                )

    async def test_authorized_refresh_preserves_google_identity(self):
        grant = await self.issue(legacy=True)
        refresh = await self.provider.load_refresh_token(
            self.client, grant.refresh_token
        )
        with self.upstream_patch():
            new = await self.provider.exchange_refresh_token(
                self.client, refresh, SCOPES
            )
        validated = await self.provider.load_access_token(new.access_token)
        self.assertEqual(validated.subject, "synthetic-subject-a")
        self.assertEqual(validated.token, "google-a")
        self.assertNotEqual(new.refresh_token, grant.refresh_token)

    async def test_conflicting_google_identity_responses_are_rejected(self):
        cases = [
            (
                {"email_verified": False},
                {
                    "id": "synthetic-subject-a",
                    "email": "approved@example.com",
                    "verified_email": True,
                },
            ),
            (
                {},
                {
                    "id": "synthetic-subject-a",
                    "email": "outside@example.com",
                    "verified_email": True,
                },
            ),
            (
                {},
                {
                    "id": "different-subject",
                    "email": "approved@example.com",
                    "verified_email": True,
                },
            ),
            (
                {},
                {
                    "id": "synthetic-subject-a",
                    "email": "approved@example.com",
                    "verified_email": False,
                },
            ),
        ]
        for info, user in cases:
            self.identities["google-a"] = identity(**info)
            self.userinfo["google-a"] = user
            code = await self.stored_code(self.provider, "google-a")
            with (
                self.subTest(info=info, user=user),
                self.assertRaises(TokenError),
            ):
                await self.provider.exchange_authorization_code(
                    self.client, code
                )

    async def test_userinfo_fallback_requires_the_same_verified_subject(self):
        del self.identities["google-a"]["email"]
        del self.identities["google-a"]["email_verified"]
        self.userinfo["google-a"] = {
            "id": "synthetic-subject-a",
            "email": "approved@example.com",
            "verified_email": True,
        }
        grant = await self.issue()
        self.assertIsNotNone(
            await self.provider.load_access_token(grant.access_token)
        )
        self.userinfo["google-a"]["id"] = "different-subject"
        self.assertIsNone(
            await self.provider.load_access_token(grant.access_token)
        )

    async def test_google_failures_deny_every_authorization_stage(self):
        grant = await self.issue(legacy=True)
        refresh = await self.provider.load_refresh_token(
            self.client, grant.refresh_token
        )
        original_get = self.http.get
        for endpoint in ("tokeninfo", "userinfo"):
            for failure in ("timeout", "connection", 429, 503, "json", "shape"):

                async def failing_get(url, **kwargs):
                    if not str(url).endswith(endpoint):
                        return await original_get(url, **kwargs)
                    if failure == "timeout":
                        raise httpx2.ReadTimeout("synthetic-sensitive-error")
                    if failure == "connection":
                        raise httpx2.ConnectError("synthetic-sensitive-error")
                    if failure == "json":
                        return httpx2.Response(200, text="not-json")
                    if failure == "shape":
                        return httpx2.Response(200, json=[identity()])
                    return httpx2.Response(
                        failure, json={"error": "synthetic-sensitive-error"}
                    )

                code = await self.stored_code(self.provider, "google-a")
                with (
                    self.subTest(endpoint=endpoint, failure=failure),
                    patch.object(self.http, "get", side_effect=failing_get),
                    patch.object(
                        self.provider._upstream_token_store,
                        "put",
                        new_callable=AsyncMock,
                    ) as put,
                    self.upstream_patch(),
                ):
                    response = await self.callback("google-a")
                    self.assertGreaterEqual(response.status_code, 400)
                    self.assertNotIn("location", response.headers)
                    with self.assertRaises(TokenError):
                        await self.provider.exchange_authorization_code(
                            self.client, code
                        )
                    with self.assertRaises(TokenError):
                        await self.provider.exchange_refresh_token(
                            self.client, refresh, SCOPES
                        )
                    self.assertIsNone(
                        await self.provider.load_access_token(
                            grant.access_token
                        )
                    )
                    put.assert_not_awaited()
                self.assertIsNotNone(
                    await self.provider._code_store.get(key=code.code)
                )
        # A failed check is not cached, and an outage does not delete the grant.
        self.assertIsNotNone(
            await self.provider.load_access_token(grant.access_token)
        )

    async def test_identity_verification_has_an_overall_deadline(self):
        grant = await self.issue(legacy=True)

        async def stalled_get(*args, **kwargs):
            await asyncio.sleep(60)

        with (
            patch.object(self.http, "get", side_effect=stalled_get),
            patch("ads_mcp.oauth_security._IDENTITY_TIMEOUT_SECONDS", 0.01),
        ):
            self.assertIsNone(
                await asyncio.wait_for(
                    self.provider.load_access_token(grant.access_token),
                    timeout=1,
                )
            )
        self.assertIsNotNone(
            await self.provider.load_access_token(grant.access_token)
        )

    async def test_google_diagnostics_cannot_leak_into_logs_or_callback(self):
        secret_diagnostic = (
            "synthetic-private-diagnostic approved@example.com "
            "synthetic-subject-a google-a synthetic-upstream-refresh"
        )
        for endpoint in ("tokeninfo", "userinfo"):
            original_get = self.http.get

            async def failing_get(url, **kwargs):
                if str(url).endswith(endpoint):
                    raise httpx2.ReadTimeout(secret_diagnostic)
                return await original_get(url, **kwargs)

            with (
                self.subTest(endpoint=endpoint),
                patch.object(self.http, "get", side_effect=failing_get),
                self.assertLogs(
                    "fastmcp.server.auth.providers.google", level="DEBUG"
                ) as google_logs,
                self.assertLogs(
                    "fastmcp.server.auth.oauth_proxy.proxy", level="DEBUG"
                ) as proxy_logs,
            ):
                response = await self.callback("google-a")
            exposed = (
                "\n".join(google_logs.output + proxy_logs.output)
                + response.body.decode()
            )
            for value in secret_diagnostic.split():
                self.assertNotIn(value, exposed)

    async def test_identity_call_count_and_absence_of_authorization_cache(self):
        grant = await self.issue(legacy=True)
        with patch.object(self.http, "get", wraps=self.http.get) as get:
            for count in (2, 4):
                self.assertIsNotNone(
                    await self.provider.load_access_token(grant.access_token)
                )
                self.assertEqual(get.await_count, count)
            self.assertIsNone(
                await self.provider.load_access_token(
                    grant.access_token + "tampered"
                )
            )
            self.assertEqual(get.await_count, 4)

    async def test_private_code_adapter_rejects_missing_mismatched_expired(
        self,
    ):
        code = await self.stored_code(self.provider, "google-a")
        stored = await self.provider._code_store.get(key=code.code)
        for record in (
            None,
            stored.model_copy(update={"client_id": "different-client"}),
            stored.model_copy(update={"expires_at": time.time() - 1}),
        ):
            with (
                self.subTest(record=record is None),
                patch.object(
                    self.provider._code_store, "get", return_value=record
                ),
                patch.object(
                    self.provider._account_verifier,
                    "require_token_response",
                    new_callable=AsyncMock,
                ) as verify,
            ):
                with self.assertRaises(TokenError):
                    await self.provider.exchange_authorization_code(
                        self.client, code
                    )
                verify.assert_not_awaited()

    async def test_code_expiring_during_google_validation_cannot_issue_grant(
        self,
    ):
        code = await self.stored_code(self.provider, "google-a")
        stored = await self.provider._code_store.get(key=code.code)

        async def verified_but_expired(response):
            stored.expires_at = time.time() - 1

        with (
            patch.object(self.provider._code_store, "get", return_value=stored),
            patch.object(
                self.provider._account_verifier,
                "require_token_response",
                side_effect=verified_but_expired,
            ),
            patch.object(
                self.provider._upstream_token_store,
                "put",
                new_callable=AsyncMock,
            ) as put,
        ):
            with self.assertRaises(TokenError):
                await self.provider.exchange_authorization_code(
                    self.client, code
                )
            put.assert_not_awaited()

    async def test_encrypted_filetree_sessions_survive_a_provider_restart(self):
        with tempfile.TemporaryDirectory(prefix="oauth-precommit-") as path:
            env = {
                "GOOGLE_ADS_MCP_STORAGE_TYPE": "filetree",
                "GOOGLE_ADS_MCP_STORAGE_PATH": path,
                "GOOGLE_ADS_MCP_JWT_SIGNING_KEY": "synthetic-stable-signing-key-for-tests",
            }
            with patch.dict(os.environ, env, clear=True):
                legacy = self.make_provider(
                    legacy=True, store=create_client_storage()
                )
                grant = await self.issue(provider=legacy)
                hardened = self.make_provider(store=create_client_storage())
            self.assertEqual(
                (await hardened.load_access_token(grant.access_token)).token,
                "google-a",
            )
            refresh = await hardened.load_refresh_token(
                self.client, grant.refresh_token
            )
            with self.upstream_patch():
                renewed = await hardened.exchange_refresh_token(
                    self.client, refresh, SCOPES
                )
            self.assertEqual(
                (await hardened.load_access_token(renewed.access_token)).token,
                "google-a",
            )

    async def test_unauthorized_refresh_cannot_update_store_or_mint_tokens(
        self,
    ):
        grant = await self.issue("google-b", legacy=True)
        refresh = await self.provider.load_refresh_token(
            self.client, grant.refresh_token
        )
        jti = self.provider.jwt_issuer.verify_token(grant.access_token)["jti"]
        mapping = await self.provider._jti_mapping_store.get(key=jti)
        before = await self.provider._upstream_token_store.get(
            key=mapping.upstream_token_id
        )
        self.upstream.refresh_token.return_value = self.response("google-b")
        with self.upstream_patch(), self.assertRaises(TokenError):
            await self.provider.exchange_refresh_token(
                self.client, refresh, SCOPES
            )
        self.assertEqual(
            before,
            await self.provider._upstream_token_store.get(
                key=mapping.upstream_token_id
            ),
        )
        self.assertIsNotNone(
            await self.provider.load_refresh_token(
                self.client, grant.refresh_token
            )
        )

    async def test_expired_google_token_transparent_refresh_also_checks_policy(
        self,
    ):
        grant = await self.issue(legacy=True)
        jti = self.provider.jwt_issuer.verify_token(grant.access_token)["jti"]
        mapping = await self.provider._jti_mapping_store.get(key=jti)
        upstream = await self.provider._upstream_token_store.get(
            key=mapping.upstream_token_id
        )
        upstream.expires_at = time.time() - 1
        await self.provider._upstream_token_store.put(
            key=upstream.upstream_token_id, value=upstream, ttl=3600
        )
        self.identities["google-a"]["expires_in"] = -1
        self.upstream.refresh_token.return_value = self.response("google-b")
        with self.upstream_patch():
            self.assertIsNone(
                await self.provider.load_access_token(grant.access_token)
            )
        after = await self.provider._upstream_token_store.get(
            key=upstream.upstream_token_id
        )
        self.assertEqual(after.access_token, "google-a")

    async def test_tampered_tokens_and_cross_client_refresh_are_denied(self):
        grant = await self.issue(legacy=True)
        self.assertIsNone(
            await self.provider.load_access_token(
                grant.access_token + "tampered"
            )
        )
        self.assertIsNone(
            await self.provider.load_access_token(grant.refresh_token)
        )
        other_client = OAuthClientInformationFull(
            client_id="different-mcp-client"
        )
        self.assertIsNone(
            await self.provider.load_refresh_token(
                other_client, grant.refresh_token
            )
        )
        self.assertIsNone(
            await self.provider.load_refresh_token(
                self.client, grant.refresh_token + "tampered"
            )
        )

    async def test_http_refresh_rejects_an_unauthorized_legacy_grant(self):
        grant = await self.issue("google-b", legacy=True)
        await self.provider.register_client(self.client)
        self.upstream.refresh_token.return_value = self.response("google-b")
        app = FastMCP(
            "Synthetic token endpoint test", auth=self.provider
        ).http_app()
        with self.upstream_patch():
            async with app.router.lifespan_context(app):
                async with httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
                ) as http:
                    response = await http.post(
                        "/token",
                        data={
                            "grant_type": "refresh_token",
                            "client_id": self.client.client_id,
                            "refresh_token": grant.refresh_token,
                        },
                    )
        self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(response.json()["error"], "invalid_grant")
        self.assertNotIn("outside@example.com", response.text)

    async def test_verifier_ignores_forged_id_token_claims(self):
        response = self.response("google-b") | {
            "id_token": "unvalidated-jwt-with-approved-identity"
        }
        self.upstream.fetch_token.return_value = response
        with self.upstream_patch():
            client = self.provider._create_upstream_oauth_client()
            with self.assertRaises(TokenError):
                await client.fetch_token(
                    url="https://oauth2.googleapis.com/token"
                )
            await client.aclose()

    async def test_endpoints_keys_and_defaults_match_google_provider(self):
        old = self.make_provider(legacy=True)
        old_routes = {
            (route.path, tuple(sorted(route.methods or [])))
            for route in old.get_routes("/mcp")
        }
        new_routes = {
            (route.path, tuple(sorted(route.methods or [])))
            for route in self.provider.get_routes("/mcp")
        }
        self.assertEqual(old_routes, new_routes)
        self.assertIn(("/auth/callback", ("GET", "HEAD")), new_routes)
        self.assertEqual(old._jwt_signing_key, self.provider._jwt_signing_key)
        self.assertEqual(
            old._extra_authorize_params, self.provider._extra_authorize_params
        )
        self.assertEqual(old.required_scopes, self.provider.required_scopes)
        self.assertTrue(self.provider._forward_pkce)
        self.assertIs(self.provider._require_authorization_consent, True)

    async def test_http_requests_enforce_policy_and_do_not_trust_identity_headers(
        self,
    ):
        good = await self.issue(legacy=True)
        bad = await self.issue("google-b", legacy=True)
        server = FastMCP(
            "Synthetic HTTP authorization test", auth=self.provider
        )
        audit = AuditMiddleware(storage=MemoryStore())
        audit.emit = AsyncMock(wraps=audit.emit)
        server.add_middleware(audit)
        calls = []

        @server.tool()
        def probe():
            token = utils._create_credentials().token
            calls.append(token)
            return token

        app = server.http_app()
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
            ) as http:

                async def call(token=None):
                    headers = {
                        "Accept": "application/json, text/event-stream",
                        "MCP-Protocol-Version": "2026-07-28",
                        "MCP-Method": "tools/call",
                        "MCP-Name": "probe",
                        "X-User-Email": "approved@example.com",
                        "X-Google-Subject": "synthetic-subject-a",
                    }
                    if token:
                        headers["Authorization"] = "Bearer " + token
                    return await http.post(
                        "/mcp",
                        headers=headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {
                                "name": "probe",
                                "arguments": {},
                                "_meta": {
                                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                                    "io.modelcontextprotocol/clientCapabilities": {},
                                },
                            },
                        },
                    )

                for token in (
                    None,
                    bad.access_token,
                    good.access_token + "tampered",
                ):
                    response = await call(token)
                    self.assertEqual(response.status_code, 401)
                self.assertEqual(calls, [])
                audit.emit.assert_not_awaited()
                with self.assertLogs("ads_mcp.audit", level="INFO") as logs:
                    response = await call(good.access_token)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(calls, ["google-a"])
                audit.emit.assert_awaited_once()
                record = audit.emit.await_args.args[0]
                self.assertEqual(record["actor"]["sub"], "synthetic-subject-a")
                for value in (
                    "approved@example.com",
                    "outside@example.com",
                    "google-a",
                    "synthetic-upstream-refresh",
                    good.access_token,
                    good.refresh_token,
                ):
                    self.assertNotIn(value, "\n".join(logs.output))

    async def test_concurrent_http_users_keep_their_own_google_credentials(
        self,
    ):
        policy = GoogleAccountPolicy.from_env(
            {
                EMAILS: "approved@example.com,outside@example.com",
                SUBJECTS: "synthetic-subject-a,synthetic-subject-b",
            }
        )
        provider = self.make_provider(policy=policy)
        grants = [
            await self.issue(token, legacy=True)
            for token in ("google-a", "google-b")
        ]
        server = FastMCP("Synthetic isolation test", auth=provider)

        @server.tool()
        async def probe():
            await asyncio.sleep(0)
            return utils._create_credentials().token

        app = server.http_app()
        env = {
            "GOOGLE_ADS_MCP_OAUTH_CLIENT_ID": CLIENT_ID,
            "GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET": "synthetic-secret",
        }
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
            ) as http:
                with (
                    patch.dict(os.environ, env),
                    patch.object(utils.google.auth, "default") as adc,
                ):
                    responses = await asyncio.gather(
                        *(
                            http.post(
                                "/mcp",
                                headers={
                                    "Authorization": "Bearer "
                                    + grant.access_token,
                                    "Accept": "application/json, text/event-stream",
                                    "MCP-Protocol-Version": "2026-07-28",
                                    "MCP-Method": "tools/call",
                                    "MCP-Name": "probe",
                                },
                                json={
                                    "jsonrpc": "2.0",
                                    "id": 1,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "probe",
                                        "arguments": {},
                                        "_meta": {
                                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                                            "io.modelcontextprotocol/clientCapabilities": {},
                                        },
                                    },
                                },
                            )
                            for grant in grants
                        )
                    )
                    adc.assert_not_called()
        for index, response in enumerate(responses):
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn(("google-a", "google-b")[index], response.text)
            self.assertNotIn(("google-b", "google-a")[index], response.text)

    async def test_existing_grants_use_current_policy_and_current_identity(
        self,
    ):
        grant = await self.issue(legacy=True)
        changed = self.make_provider(
            policy=GoogleAccountPolicy.from_env({EMAILS: "outside@example.com"})
        )
        self.assertIsNone(await changed.load_access_token(grant.access_token))
        self.assertIsNotNone(
            await self.provider.load_access_token(grant.access_token)
        )
        self.identities["google-a"]["email_verified"] = False
        self.assertIsNone(
            await self.provider.load_access_token(grant.access_token)
        )


class TestCredentialIsolation(unittest.TestCase):
    def test_remote_missing_or_empty_credentials_never_use_adc(self):
        env = {
            "GOOGLE_ADS_MCP_OAUTH_CLIENT_ID": CLIENT_ID,
            "GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET": "synthetic-secret",
        }
        for token in (
            None,
            AccessToken(token="", client_id="synthetic-client", scopes=[]),
        ):
            with (
                self.subTest(token=token),
                patch.dict(os.environ, env, clear=True),
                patch(
                    "fastmcp.server.dependencies.get_access_token",
                    return_value=token,
                ),
                patch.object(utils.google.auth, "default") as adc,
            ):
                with self.assertRaises(ToolError):
                    utils._create_credentials()
                adc.assert_not_called()

    def test_local_stdio_adc_remains_available(self):
        credentials = MagicMock()
        with (
            patch.dict(os.environ, {}, clear=True),
            patch(
                "fastmcp.server.dependencies.get_access_token",
                return_value=None,
            ),
            patch.object(
                utils.google.auth,
                "default",
                return_value=(credentials, "synthetic-project"),
            ) as adc,
        ):
            self.assertIs(utils._create_credentials(), credentials)
            adc.assert_called_once_with(scopes=[utils._ADS_SCOPE])

    def test_remote_infrastructure_can_still_resolve_adc(self):
        try:
            from google.auth.credentials import AnonymousCredentials
            from key_value.aio.stores.firestore import FirestoreStore
        except ImportError:
            self.skipTest("Optional Firestore backend not installed")
        env = {
            "GOOGLE_ADS_MCP_STORAGE_TYPE": "firestore",
            "GOOGLE_ADS_MCP_OAUTH_CLIENT_ID": CLIENT_ID,
            "GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET": "synthetic-secret",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(
                utils.google.auth,
                "default",
                return_value=(AnonymousCredentials(), "synthetic-project"),
            ) as adc,
        ):
            store = create_client_storage()
            self.assertIsInstance(store.key_value, FirestoreStore)
            self.assertTrue(adc.called)


if __name__ == "__main__":
    unittest.main()
