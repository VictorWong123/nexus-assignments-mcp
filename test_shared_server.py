import asyncio
import base64
import hashlib
import hmac
import importlib
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from fastmcp.server.auth.providers.jwt import RSAKeyPair

from hosted_credentials import CredentialNotLinked, VaultError


SHARED_ENV = {
    "NEXUS_SHARED_MODE": "1",
    "NEXUS_DESCOPE_PROJECT_ID": "P3Jl0aRvt7UXBxEaLnG2xqKvOJcm",
    "NEXUS_DESCOPE_OUTBOUND_KEY": "test-management-key",
    "NEXUS_CONNECTION_ID": "union-nexus",
    "NEXUS_LINK_CLIENT_ID": "native-link-client",
    "NEXUS_ALLOWED_LINKS": '{"owner-subject": 101, "friend-subject": 202}',
}


class FakeVault:
    def __init__(self, self_service=False):
        self.config = SimpleNamespace(
            project_id=SHARED_ENV["NEXUS_DESCOPE_PROJECT_ID"],
            link_client_id=SHARED_ENV["NEXUS_LINK_CLIENT_ID"],
            self_service_enabled=self_service,
            setup_flow_id="setup-flow",
            connector_key="connector-key-that-is-at-least-32-bytes",
            identity_key="identity-key-that-is-at-least-32-bytes",
            identity_overrides={},
            preview_setup_secret_sha256="",
            browser_handoff_enabled=False,
            browser_handoff_flow_id="",
            browser_handoff_app_id="TPA" + "a" * 24,
            browser_handoff_plugin_url="https://chatgpt.com/plugins",
            chatgpt_self_service=False,
        )
        self.expected = {"owner-subject": 101, "friend-subject": 202}
        self.tokens = {}
        self.failure = None
        self.handoff_login_ids = []
        self.handoff_bindings = []

    def expected_moodle_user_id(self, subject):
        return self.expected.get(subject)

    def subject_allowed(self, subject):
        return subject in self.expected or (
            self.config.self_service_enabled
            and isinstance(subject, str)
            and subject.startswith("U")
            and len(subject) >= 17
        )

    def fetch(self, subject):
        if self.failure:
            raise self.failure
        try:
            return self.tokens[subject]
        except KeyError:
            raise CredentialNotLinked("not linked") from None

    def store(self, subject, token):
        if self.failure:
            raise self.failure
        self.tokens[subject] = token

    def delete(self, subject):
        if self.failure:
            raise self.failure
        self.tokens.pop(subject, None)

    def browser_handoff_token(self, login_id, *, read_binding=None):
        if self.failure:
            raise self.failure
        self.handoff_login_ids.append(login_id)
        self.handoff_bindings.append(read_binding)
        return "h" * 48


def _import_shared_server():
    sys.modules.pop("shared_server", None)
    with patch.dict(os.environ, SHARED_ENV, clear=True):
        return importlib.import_module("shared_server")


class SharedServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shared = _import_shared_server()
        cls.keys = RSAKeyPair.generate()

    def setUp(self):
        self.vault = FakeVault()
        verifier = self.shared._build_token_verifier(self.keys.public_key)
        with patch.dict(os.environ, SHARED_ENV, clear=True):
            self.app = self.shared.build_shared_app(verifier, self.vault)

    def token(
        self,
        *,
        subject="owner-subject",
        issuer=None,
        audience=None,
        scopes=None,
        client_id=None,
        nexus_identity=None,
        read_binding=None,
    ):
        claims = {"azp": client_id} if client_id else {}
        if nexus_identity is not None:
            claims["nexus_identity"] = nexus_identity
        if read_binding is not None:
            claims[self.shared.READ_BINDING_CLAIM] = read_binding
        return self.keys.create_token(
            subject=subject,
            issuer=issuer or self.shared.DESCOPE_ISSUER,
            audience=audience or self.shared.RESOURCE_AUDIENCE,
            scopes=scopes if scopes is not None else [self.shared.READ_SCOPE],
            additional_claims=claims or None,
        )

    async def request(
        self, method, path, token=None, json_body=None, raw_body=None, extra_headers=None
    ):
        headers = {"Accept": "application/json, text/event-stream"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        headers.update(extra_headers or {})
        async with self.app.router.lifespan_context(self.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url=self.shared.PUBLIC_BASE_URL,
            ) as client:
                return await client.request(
                    method,
                    path,
                    headers=headers,
                    json=json_body if raw_body is None else None,
                    content=raw_body,
                )

    def initialize(self, token=None):
        return asyncio.run(
            self.request(
                "POST",
                self.shared.MCP_PATH,
                token,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
            )
        )

    def test_shared_http_requires_bearer_token(self):
        self.assertEqual(self.initialize().status_code, 401)

    def test_shared_http_rejects_missing_scope(self):
        response = self.initialize(self.token(scopes=[self.shared.LINK_SCOPE]))
        self.assertEqual(response.status_code, 403)

    def test_shared_http_rejects_wrong_audience_or_issuer(self):
        self.assertEqual(
            self.initialize(self.token(audience="https://example.com/mcp")).status_code,
            401,
        )
        self.assertEqual(
            self.initialize(self.token(issuer="https://example.com")).status_code,
            401,
        )

    def test_shared_http_accepts_exact_auth_contract_and_keeps_schemas(self):
        self.assertEqual(self.initialize(self.token()).status_code, 200)
        tools = asyncio.run(self.shared.mcp.list_tools())
        self.assertEqual(
            [tool.name for tool in tools],
            [
                "list_courses", "list_assignments", "assignment_status",
                "course_contents", "read_file", "grade_overview",
                "course_grades", "calendar_events", "list_discussions",
                "read_discussion", "list_quizzes",
            ],
        )

    def test_link_config_is_public_and_contains_no_secret(self):
        response = asyncio.run(
            self.request("GET", self.shared.LINK_PATH + "/config")
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["client_id"], SHARED_ENV["NEXUS_LINK_CLIENT_ID"])
        self.assertEqual(payload["scope"], self.shared.LINK_SCOPE)
        self.assertNotIn("preview_restricted", payload)
        self.assertNotIn("management", json.dumps(payload).lower())
        self.assertEqual(response.headers["cache-control"], "no-store")

        self.vault.config.preview_setup_secret_sha256 = hashlib.sha256(
            b"preview-code"
        ).hexdigest()
        restricted = asyncio.run(
            self.request("GET", self.shared.LINK_PATH + "/config")
        )
        self.assertIs(restricted.json()["preview_restricted"], True)

        self.vault.config.browser_handoff_enabled = True
        self.vault.config.browser_handoff_flow_id = "handoff-flow"
        handoff = asyncio.run(
            self.request("GET", self.shared.LINK_PATH + "/config")
        ).json()["browser_handoff_url"]
        self.assertEqual(
            handoff,
            self.shared.PUBLIC_BASE_URL + self.shared.BROWSER_CONTINUE_PATH,
        )

    def test_separate_setup_issuer_cannot_read_and_reader_cannot_link(self):
        setup_issuer = "https://api.descope.com/fixture-setup"
        setup_audience = "https://example.com/fixture-setup"
        reader = self.shared._build_token_verifier(self.keys.public_key)
        setup = self.shared._build_token_verifier(
            self.keys.public_key, issuer=setup_issuer, audience=setup_audience
        )
        with patch.dict(os.environ, SHARED_ENV, clear=True):
            self.app = self.shared.build_shared_app(reader, self.vault, setup_token_verifier=setup)
        launcher_claims = {
            "client_id": SHARED_ENV["NEXUS_LINK_CLIENT_ID"],
            "scopes": [self.shared.LINK_SCOPE, self.shared.READ_SCOPE],
        }
        setup_token = self.token(issuer=setup_issuer, audience=setup_audience, **launcher_claims)
        self.assertEqual(self.initialize(setup_token).status_code, 401)
        self.assertEqual(
            asyncio.run(self.request("GET", self.shared.LINK_PATH, setup_token)).status_code, 200
        )
        reader_cannot_link = self.token(**launcher_claims)
        self.assertEqual(
            asyncio.run(self.request("GET", self.shared.LINK_PATH, reader_cannot_link)).status_code, 401
        )

    def test_browser_handoff_carries_only_read_consent_for_configured_client(self):
        self.vault.config.browser_handoff_enabled = True
        self.vault.config.browser_handoff_flow_id = "handoff-flow"
        origin = self.shared.PUBLIC_BASE_URL
        token = "t" * 48
        start = self.shared.BROWSER_CONTINUE_PATH
        self.assertEqual(asyncio.run(self.request(
            "POST", start, json_body={"token": token}, extra_headers={"Origin": "https://other.example"},
        )).status_code, 403)
        self.assertEqual(asyncio.run(self.request(
            "GET", start, extra_headers={"Sec-Fetch-Site": "cross-site"},
        )).status_code, 403)
        response = asyncio.run(self.request(
            "POST", start, json_body={"token": token}, extra_headers={"Origin": origin},
        ))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        cookie = response.headers["set-cookie"]
        for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Max-Age=300"):
            self.assertIn(attribute, cookie)
        params = {
            "application_scopes": "nexus:read offline_access",
            "oidc_error_redirect_uri": "https://chatgpt.com/connector/oauth/callback",
            "oidc_resource": self.shared.RESOURCE_AUDIENCE,
            "third_party_app_id": self.vault.config.browser_handoff_app_id,
            "third_party_app_state_id": "s-" + "a" * 48,
        }

        def consent(values, extra="", with_cookie=True):
            return asyncio.run(self.request(
                "GET", self.shared.BROWSER_CONSENT_PATH + "?" + urlencode(values) + extra,
                extra_headers={"Cookie": cookie.split(";", 1)[0]} if with_cookie else {},
            ))

        for change in ({"application_scopes": "nexus:read nexus:link"},
                       {"third_party_app_id": "TPA" + "b" * 24},
                       {"oidc_error_redirect_uri": "https://chatgpt.com.attacker.example/callback"}):
            self.assertEqual(consent({**params, **change}).status_code, 400)
        self.assertEqual(consent(params, "&third_party_app_id=duplicate").status_code, 400)
        self.assertNotIn("t", parse_qs(urlsplit(consent(params, with_cookie=False).headers["location"]).query))
        forwarded = consent(params, "&t=fake&flow=untrusted")
        self.assertEqual(forwarded.status_code, 303)
        target = urlsplit(forwarded.headers["location"])
        self.assertEqual(target.netloc, "api.descope.com")
        self.assertEqual(parse_qs(target.query)["flow"], ["handoff-flow"])
        self.assertEqual(parse_qs(target.query)["t"], [token])
        self.assertIn("Max-Age=0", forwarded.headers["set-cookie"])
        self.vault.config.chatgpt_self_service = True
        self.assertIn("Start Nexus setup", consent(params, with_cookie=False).text)
        self.assertEqual(consent({**params, "third_party_app_id": "TPA" + "b" * 24}).status_code, 303)
        self.assertEqual(consent({**params, "third_party_app_id": "not-a-client"}).status_code, 400)
        self.assertEqual(
            consent({**params, "oidc_error_redirect_uri": "https://other.example/callback"}).status_code,
            400,
        )

    def link_token(
        self,
        *,
        subject="owner-subject",
        client_id=None,
        scopes=None,
        nexus_identity=None,
    ):
        return self.token(
            subject=subject,
            client_id=client_id or SHARED_ENV["NEXUS_LINK_CLIENT_ID"],
            scopes=scopes or [self.shared.LINK_SCOPE],
            nexus_identity=nexus_identity,
        )

    def test_self_service_link_requires_signed_moodle_identity(self):
        self.vault.config.self_service_enabled = True
        subject = "U1234567890abcdef"
        missing = asyncio.run(
            self.request("GET", self.shared.LINK_PATH, self.link_token(subject=subject))
        )
        self.assertEqual(missing.status_code, 403)
        identity = self.shared._enrollment.identity_for_user_id(303)
        token = self.link_token(subject=subject, nexus_identity=identity)
        self.assertEqual(
            asyncio.run(self.request("GET", self.shared.LINK_PATH, token)).json(),
            {"eligible": True},
        )
        with patch.object(
            self.shared, "validate_nexus_token", return_value={"userid": 303}
        ) as validate:
            response = asyncio.run(
                self.request(
                    "PUT", self.shared.LINK_PATH, token, {"token": "a" * 32}
                )
            )
        self.assertEqual(response.json(), {"linked": True})
        validate.assert_called_once_with("a" * 32, expected_user_id=None)

        invalid = self.link_token(subject=subject, nexus_identity="not-an-identity")
        self.assertEqual(
            asyncio.run(self.request("GET", self.shared.LINK_PATH, invalid)).status_code,
            403,
        )
        wrong = self.link_token(subject=subject, nexus_identity="x" * 43)
        with patch.object(
            self.shared, "validate_nexus_token", return_value={"userid": 303}
        ):
            mismatch = asyncio.run(
                self.request(
                    "PUT", self.shared.LINK_PATH, wrong, {"token": "b" * 32}
                )
            )
        self.assertEqual(mismatch.status_code, 403)
        self.assertEqual(self.vault.tokens[subject], "a" * 32)

    def test_disabling_self_service_revokes_nonlegacy_link_tokens(self):
        subject = "U1234567890abcdef"
        identity = self.shared._enrollment.identity_for_user_id(303)
        token = self.link_token(subject=subject, nexus_identity=identity)
        for method in ("GET", "PUT", "DELETE"):
            with self.subTest(method=method):
                response = asyncio.run(
                    self.request(
                        method,
                        self.shared.LINK_PATH,
                        token,
                        {"token": "a" * 32} if method == "PUT" else None,
                    )
                )
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.vault.tokens, {})

    def test_browser_handoff_requires_linked_matching_self_service_identity(self):
        self.vault.config.self_service_enabled = True
        self.vault.config.chatgpt_self_service = True
        self.vault.config.browser_handoff_enabled = True
        self.vault.config.browser_handoff_flow_id = "handoff-flow"
        subject = "U1234567890abcdef"
        identity = self.shared._enrollment.identity_for_user_id(303)
        link_token = self.link_token(subject=subject, nexus_identity=identity)
        self.vault.tokens[subject] = "a" * 32
        with patch.object(
            self.shared,
            "validate_nexus_token",
            return_value={"userid": 303},
        ) as validate:
            response = asyncio.run(
                self.request(
                    "POST", self.shared.HANDOFF_PATH, link_token
                )
            )
        self.assertEqual(response.json(), {"token": "h" * 48})
        validate.assert_called_once_with("a" * 32, expected_user_id=None)
        self.assertEqual(
            self.vault.handoff_login_ids,
            [self.shared._enrollment.login_id(303)],
        )
        self.assertEqual(
            self.vault.handoff_bindings, [self.shared._enrollment.read_binding(subject)]
        )

        wrong_identity = self.link_token(
            subject=subject, nexus_identity="x" * 43
        )
        with patch.object(
            self.shared,
            "validate_nexus_token",
            return_value={"userid": 303},
        ):
            denied = asyncio.run(
                self.request(
                    "POST", self.shared.HANDOFF_PATH, wrong_identity
                )
            )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(len(self.vault.handoff_login_ids), 1)

        self.vault.tokens.clear()
        unlinked = asyncio.run(
            self.request("POST", self.shared.HANDOFF_PATH, link_token)
        )
        self.assertEqual(unlinked.status_code, 403)
        self.assertEqual(len(self.vault.handoff_login_ids), 1)

        read_token = self.token(
            subject=subject,
            scopes=[self.shared.READ_SCOPE],
            client_id=SHARED_ENV["NEXUS_LINK_CLIENT_ID"],
            nexus_identity=identity,
        )
        wrong_scope = asyncio.run(
            self.request("POST", self.shared.HANDOFF_PATH, read_token)
        )
        self.assertIn(wrong_scope.status_code, (401, 403))

    def test_enrollment_requires_provider_attestation_and_binds_identity(self):
        disabled = asyncio.run(
            self.request(
                "POST", self.shared.ENROLL_CHALLENGE_PATH, json_body={}
            )
        )
        self.assertEqual(disabled.status_code, 404)
        self.vault.config.self_service_enabled = True
        context = {
            "flow_execution_id": "flow_execution_123456",
            "flow_id": "setup-flow",
            "redirect_uri": "http://127.0.0.1:43123/callback",
            "client_marker": SHARED_ENV["NEXUS_LINK_CLIENT_ID"],
            "scope": self.shared.LINK_SCOPE,
            "resource": self.shared.RESOURCE_AUDIENCE,
        }

        def signed(payload):
            raw = json.dumps(payload, separators=(",", ":")).encode()
            signature = base64.b64encode(
                hmac.new(
                    self.vault.config.connector_key.encode(), raw, hashlib.sha256
                ).digest()
            ).decode()
            return raw, {"x-descope-webhook-s256": signature}

        raw, headers = signed(context)
        challenge_response = asyncio.run(
            self.request(
                "POST",
                self.shared.ENROLL_CHALLENGE_PATH,
                raw_body=raw,
                extra_headers=headers,
            )
        )
        self.assertEqual(challenge_response.status_code, 200)
        challenge = challenge_response.json()["challenge"]
        with patch.object(self.shared, "validate_nexus_enrollment") as validate:
            forged = asyncio.run(
                self.request(
                    "POST",
                    self.shared.ENROLL_PROOF_PATH,
                    json_body={"challenge": "forged.challenge", "token": "a" * 32},
                )
            )
        self.assertEqual(forged.status_code, 403)
        validate.assert_not_called()

        self.vault.config.preview_setup_secret_sha256 = hashlib.sha256(
            b"preview-code"
        ).hexdigest()
        for preview_code in (None, "wrong-code"):
            with self.subTest(preview_code=preview_code), patch.object(
                self.shared, "validate_nexus_enrollment"
            ) as validate:
                payload = {"challenge": challenge, "token": "a" * 32}
                if preview_code is not None:
                    payload["preview_setup_code"] = preview_code
                denied = asyncio.run(
                    self.request(
                        "POST", self.shared.ENROLL_PROOF_PATH, json_body=payload
                    )
                )
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json(), {"error": "preview_access_denied"})
            validate.assert_not_called()
        with patch.object(
            self.shared,
            "validate_nexus_enrollment",
            return_value={"userid": 303, "email": "student@union.edu"},
        ):
            proof_response = asyncio.run(
                self.request(
                    "POST",
                    self.shared.ENROLL_PROOF_PATH,
                    json_body={
                        "challenge": challenge,
                        "token": "a" * 32,
                        "preview_setup_code": "preview-code",
                    },
                )
            )
        proof = proof_response.json()["proof"]
        raw, headers = signed({**context, "proof": proof})
        response = asyncio.run(
            self.request(
                "POST",
                self.shared.ENROLL_VERIFY_PATH,
                raw_body=raw,
                extra_headers=headers,
            )
        )
        identity = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertRegex(identity["nexus_identity"], r"^[A-Za-z0-9_-]{43}$")
        self.assertNotIn("303", identity["external_id"])

        bad_raw, _ = signed({**context, "client_marker": "other", "proof": proof})
        bad_context = asyncio.run(
            self.request(
                "POST",
                self.shared.ENROLL_VERIFY_PATH,
                raw_body=bad_raw,
                extra_headers={"x-descope-webhook-s256": "invalid"},
            )
        )
        self.assertEqual(bad_context.status_code, 401)
        bad_raw, bad_headers = signed(
            {**context, "redirect_uri": "http://127.0.0.1:44444/callback", "proof": proof}
        )
        mismatch = asyncio.run(
            self.request(
                "POST",
                self.shared.ENROLL_VERIFY_PATH,
                raw_body=bad_raw,
                extra_headers=bad_headers,
            )
        )
        self.assertEqual(mismatch.status_code, 403)

    def test_link_preflight_rejects_wrong_client_scope_and_uninvited_user(self):
        wrong_client = asyncio.run(
            self.request("GET", self.shared.LINK_PATH, self.link_token(client_id="other"))
        )
        wrong_scope = asyncio.run(
            self.request("GET", self.shared.LINK_PATH, self.token())
        )
        uninvited = asyncio.run(
            self.request(
                "GET",
                self.shared.LINK_PATH,
                self.link_token(subject="uninvited"),
            )
        )
        self.assertEqual(wrong_client.status_code, 401)
        self.assertEqual(wrong_scope.status_code, 401)
        self.assertEqual(uninvited.status_code, 403)

    def test_link_reconnect_and_unlink_are_scoped_to_signed_subject(self):
        token = self.link_token()
        preflight = asyncio.run(
            self.request("GET", self.shared.LINK_PATH, token)
        )
        self.assertEqual(preflight.json(), {"eligible": True})
        with patch.object(self.shared, "validate_nexus_token") as validate:
            linked = asyncio.run(
                self.request(
                    "PUT",
                    self.shared.LINK_PATH,
                    token,
                    {"token": "a" * 32},
                )
            )
            validate.assert_called_once_with("a" * 32, expected_user_id=101)
        self.assertEqual(linked.json(), {"linked": True})
        self.assertEqual(self.vault.tokens, {"owner-subject": "a" * 32})

        with patch.object(self.shared, "validate_nexus_token"):
            asyncio.run(
                self.request(
                    "PUT",
                    self.shared.LINK_PATH,
                    token,
                    {"token": "b" * 32},
                )
            )
        self.assertEqual(self.vault.tokens, {"owner-subject": "b" * 32})
        unlinked = asyncio.run(
            self.request("DELETE", self.shared.LINK_PATH, token)
        )
        self.assertEqual(unlinked.json(), {"linked": False})
        self.assertEqual(self.vault.tokens, {})

    def test_link_rejects_bad_body_identity_and_vault_failures(self):
        token = self.link_token()
        oversized = asyncio.run(
            self.request(
                "PUT", self.shared.LINK_PATH, token, {"token": "x" * 2048}
            )
        )
        self.assertEqual(oversized.status_code, 413)
        with patch.object(
            self.shared,
            "validate_nexus_token",
            side_effect=self.shared.NexusCredentialError("mismatch"),
        ):
            mismatch = asyncio.run(
                self.request(
                    "PUT", self.shared.LINK_PATH, token, {"token": "a" * 32}
                )
            )
        self.assertEqual(mismatch.status_code, 403)
        self.vault.failure = VaultError("secret provider detail")
        unavailable = asyncio.run(
            self.request("DELETE", self.shared.LINK_PATH, token)
        )
        self.assertEqual(
            unavailable.json(), {"error": "credential_service_unavailable"}
        )

    def test_two_users_receive_only_their_request_scoped_nexus_data(self):
        self.vault.config.self_service_enabled = True
        self.vault.config.chatgpt_self_service = True
        owner = "U" + "a" * 24
        friend = "U" + "b" * 24
        self.vault.tokens = {
            owner: "a" * 32,
            friend: "b" * 32,
        }

        def moodle_call(client, function, **params):
            self.assertEqual(
                function,
                "core_course_get_enrolled_courses_by_timeline_classification",
            )
            marker = "owner-only" if client.token == "a" * 32 else "friend-only"
            return {
                "courses": [
                    {
                        "id": 1,
                        "fullname": marker,
                        "shortname": marker,
                        "startdate": 0,
                        "enddate": 0,
                    }
                ]
            }

        async def run():
            async with self.app.router.lifespan_context(self.app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=self.app),
                    base_url=self.shared.PUBLIC_BASE_URL,
                ) as client:
                    payload = {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "list_courses", "arguments": {}},
                    }

                    async def call(subject, binding_subject=None, scopes=None):
                        binding = None
                        if binding_subject is not None:
                            binding = self.shared._enrollment.read_binding(binding_subject)
                        jwt = self.token(subject=subject, read_binding=binding, scopes=scopes)
                        return await client.post(
                            self.shared.MCP_PATH,
                            headers={
                                "Authorization": f"Bearer {jwt}",
                                "Accept": "application/json, text/event-stream",
                            },
                            json=payload,
                        )

                    return await asyncio.gather(
                        call(owner, owner), call(friend, friend),
                        call(friend, owner), call(friend),
                        call(friend, friend, [self.shared.READ_SCOPE, self.shared.LINK_SCOPE]),
                    )

        with (
            patch("server.MoodleClient.call", moodle_call),
            patch.dict(os.environ, SHARED_ENV, clear=True),
        ):
            owner_response, friend_response, *denied = asyncio.run(run())
        self.assertEqual(owner_response.status_code, 200)
        self.assertEqual(friend_response.status_code, 200)
        self.assertIn("owner-only", owner_response.text)
        self.assertNotIn("friend-only", owner_response.text)
        self.assertIn("friend-only", friend_response.text)
        self.assertNotIn("owner-only", friend_response.text)
        for response in denied:
            self.assertIn("Nexus connector needs authorization", response.text)
            self.assertNotIn("friend-only", response.text)

    def test_shared_http_refuses_owner_credentials_and_missing_vault_config(self):
        with patch.dict(
            os.environ,
            {"NEXUS_SHARED_MODE": "1", "NEXUS_TOKEN": "owner"},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "refuses owner"):
                self.shared.build_shared_app(vault=self.vault)
        with patch.dict(os.environ, {"NEXUS_SHARED_MODE": "1"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "configuration is incomplete"):
                self.shared.build_shared_app()
