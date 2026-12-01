import json
import os
import base64
import hashlib
import hmac
import unittest
from unittest.mock import patch

from hosted_credentials import (
    CredentialNotLinked,
    DescopeCredentialVault,
    DescopeEnrollment,
    HostedCredentialConfig,
    READ_BINDING_CLAIM,
    VaultError,
)
from nexus_auth import APP_USER_AGENT


class Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self, _limit):
        return self.payload


class Opener:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return Response(response)


def config(**changes):
    values = {
        "project_id": "project",
        "management_key": "management",
        "connection_id": "union-nexus",
        "link_client_id": "native-client",
        "allowed_links": {"owner": 101, "friend": 202},
    }
    values.update(changes)
    return HostedCredentialConfig(**values)


class HostedCredentialTest(unittest.TestCase):
    def test_private_preview_owner_blocks_other_subjects_before_vault_access(self):
        owner = "U" + "a" * 24
        opener = Opener([])
        vault = DescopeCredentialVault(
            config(
                self_service_enabled=True,
                preview_owner_subject_sha256=hashlib.sha256(owner.encode()).hexdigest(),
            ),
            opener,
        )
        self.assertTrue(vault.subject_allowed(owner))
        for subject in ("U" + "b" * 24, "friend"):
            with self.assertRaises(VaultError):
                vault.fetch(subject)
        self.assertEqual(opener.requests, [])

    def test_environment_requires_unique_explicit_invites(self):
        base = {
            "NEXUS_DESCOPE_PROJECT_ID": "project",
            "NEXUS_DESCOPE_OUTBOUND_KEY": "management",
            "NEXUS_CONNECTION_ID": "union-nexus",
            "NEXUS_LINK_CLIENT_ID": "native-client",
            "NEXUS_ALLOWED_LINKS": '{"owner": 101, "friend": 202}',
        }
        with patch.dict(os.environ, base, clear=True):
            loaded = HostedCredentialConfig.from_environment()
        self.assertEqual(loaded.allowed_links, {"owner": 101, "friend": 202})
        with patch.dict(
            os.environ,
            {**base, "NEXUS_ALLOWED_LINKS": '{"owner": 101, "alias": 101}'},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "unique"):
                HostedCredentialConfig.from_environment()
        with patch.dict(
            os.environ,
            {**base, "NEXUS_ALLOWED_LINKS": '{" owner": 101}'},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "map Descope subjects"):
                HostedCredentialConfig.from_environment()

    def test_self_service_environment_requires_flow_and_signing_keys(self):
        base = {
            "NEXUS_DESCOPE_PROJECT_ID": "project",
            "NEXUS_DESCOPE_OUTBOUND_KEY": "outbound",
            "NEXUS_CONNECTION_ID": "union-nexus",
            "NEXUS_LINK_CLIENT_ID": "native-client",
            "NEXUS_ALLOWED_LINKS": '{"owner": 101}',
            "NEXUS_SELF_SERVICE_ENABLED": "1",
            "NEXUS_SETUP_FLOW_ID": "setup-flow",
            "NEXUS_DESCOPE_CONNECTOR_KEY": "c" * 32,
            "NEXUS_IDENTITY_KEY": "i" * 32,
        }
        with patch.dict(os.environ, base, clear=True):
            loaded = HostedCredentialConfig.from_environment()
        self.assertTrue(loaded.self_service_enabled)
        self.assertEqual(loaded.setup_flow_id, "setup-flow")
        self.assertEqual(loaded.preview_setup_secret_sha256, "")
        self.assertFalse(loaded.browser_handoff_enabled)

        handoff = {
            **base,
            "NEXUS_DESCOPE_HANDOFF_KEY": "h" * 32,
            "NEXUS_BROWSER_HANDOFF_FLOW_ID": "handoff-flow",
            "NEXUS_BROWSER_HANDOFF_APP_ID": "TPA" + "a" * 24,
            "NEXUS_PREVIEW_SETUP_SECRET_SHA256": "a" * 64,
        }
        with patch.dict(os.environ, handoff, clear=True):
            loaded = HostedCredentialConfig.from_environment()
        self.assertTrue(loaded.browser_handoff_enabled)
        student = {
            **base,
            "NEXUS_ALLOWED_LINKS": "{}",
            "NEXUS_CHATGPT_SELF_SERVICE": "1",
            "NEXUS_DESCOPE_HANDOFF_KEY": "h" * 32,
            "NEXUS_BROWSER_HANDOFF_FLOW_ID": "handoff-flow",
        }
        with patch.dict(os.environ, student, clear=True):
            loaded = HostedCredentialConfig.from_environment()
        self.assertTrue(loaded.browser_handoff_enabled)
        self.assertEqual(loaded.allowed_links, {})
        for gate, value in (
            ("NEXUS_PREVIEW_SETUP_SECRET_SHA256", "a" * 64),
            ("NEXUS_BROWSER_HANDOFF_APP_ID", "TPA" + "a" * 24),
            ("NEXUS_DESCOPE_HANDOFF_KEY", ""),
        ):
            with patch.dict(os.environ, {**student, gate: value}, clear=True):
                with self.assertRaises(RuntimeError):
                    HostedCredentialConfig.from_environment()

        digest = hashlib.sha256(b"preview-code").hexdigest()
        with patch.dict(
            os.environ,
            {**base, "NEXUS_PREVIEW_SETUP_SECRET_SHA256": digest},
            clear=True,
        ):
            loaded = HostedCredentialConfig.from_environment()
        self.assertEqual(loaded.preview_setup_secret_sha256, digest)

        for changes in (
            {"NEXUS_IDENTITY_KEY": "short"},
            {"NEXUS_DESCOPE_CONNECTOR_KEY": "short"},
            {"NEXUS_SETUP_FLOW_ID": "bad flow"},
            {"NEXUS_PREVIEW_SETUP_SECRET_SHA256": "A" * 64},
            {"NEXUS_PREVIEW_SETUP_SECRET_SHA256": "not-a-digest"},
            {"NEXUS_DESCOPE_HANDOFF_KEY": "h" * 32},
            {"NEXUS_BROWSER_HANDOFF_FLOW_ID": "handoff-flow"},
            {
                "NEXUS_DESCOPE_HANDOFF_KEY": "short",
                "NEXUS_BROWSER_HANDOFF_FLOW_ID": "handoff-flow",
            },
        ):
            with self.subTest(changes=changes), patch.dict(
                os.environ, {**base, **changes}, clear=True
            ):
                with self.assertRaises(RuntimeError):
                    HostedCredentialConfig.from_environment()

    def test_browser_handoff_uses_dedicated_key_and_short_lived_token(self):
        opener = Opener([json.dumps({"token": "x" * 48}).encode()])
        vault = DescopeCredentialVault(
            config(
                browser_handoff_key="handoff-key-that-is-at-least-32-bytes",
                browser_handoff_flow_id="handoff-flow",
                browser_handoff_app_id="TPA" + "a" * 24,
                preview_setup_secret_sha256="a" * 64,
            ),
            opener,
        )
        self.assertEqual(vault.browser_handoff_token("nexus:opaque"), "x" * 48)
        request, _ = opener.requests[0]
        self.assertTrue(
            request.full_url.endswith("/v1/mgmt/user/signin/embeddedlink")
        )
        self.assertEqual(
            request.headers["Authorization"],
            "Bearer project:handoff-key-that-is-at-least-32-bytes",
        )
        self.assertEqual(request.headers["User-agent"], APP_USER_AGENT)
        self.assertEqual(
            json.loads(request.data),
            {"loginId": "nexus:opaque", "customClaims": {}, "timeout": 300},
        )
        student_opener = Opener([json.dumps({"token": "x" * 48}).encode()])
        student_vault = DescopeCredentialVault(
            config(
                chatgpt_self_service=True,
                browser_handoff_key="handoff-key-that-is-at-least-32-bytes",
                browser_handoff_flow_id="handoff-flow",
            ),
            student_opener,
        )
        with self.assertRaises(VaultError):
            student_vault.browser_handoff_token("nexus:opaque")
        binding = "a" * 64
        student_vault.browser_handoff_token("nexus:opaque", read_binding=binding)
        request, _ = student_opener.requests[0]
        self.assertEqual(json.loads(request.data)["customClaims"], {READ_BINDING_CLAIM: binding})

    def test_enrollment_assertions_bind_provider_context_and_opaque_identity(self):
        enrollment = DescopeEnrollment(
            config(
                self_service_enabled=True,
                setup_flow_id="setup-flow",
                connector_key="connector-key-that-is-at-least-32-bytes",
                identity_key="identity-key-that-is-at-least-32-bytes",
            )
        )
        context = enrollment.provider_context(
            {
                "flow_execution_id": "flow_execution_123456",
                "flow_id": "setup-flow",
                "redirect_uri": "http://127.0.0.1:43123/callback",
                "client_marker": "native-client",
                "scope": "nexus:link",
                "resource": "https://union-nexus-mcp.vercel.app/mcp",
            }
        )
        alias = enrollment.login_id(303)
        self.assertEqual(alias, enrollment.login_id(303))
        self.assertNotIn("303", alias)
        challenge = enrollment.issue_challenge(context, now=1_000)
        proof = enrollment.issue_proof(challenge, 303, now=1_001)
        identity = enrollment.verify_proof(proof, context, now=1_002)
        self.assertEqual(identity["external_id"], alias)
        self.assertEqual(
            identity["nexus_identity"], enrollment.identity_for_user_id(303)
        )

        for name, value in (
            ("flow_execution_id", "other_flow_execution"),
            ("redirect_uri", "http://127.0.0.1:44444/callback"),
            ("client_marker", "other-client"),
        ):
            with self.subTest(name=name), self.assertRaises(VaultError):
                enrollment.verify_proof(proof, {**context, name: value}, now=1_002)
        with self.assertRaisesRegex(VaultError, "expired"):
            enrollment.verify_proof(proof, context, now=1_302)

    def test_enrollment_normalizes_singleton_scope_and_resource_arrays(self):
        enrollment = DescopeEnrollment(
            config(
                self_service_enabled=True,
                setup_flow_id="setup-flow",
                connector_key="connector-key-that-is-at-least-32-bytes",
                identity_key="identity-key-that-is-at-least-32-bytes",
            )
        )
        context = enrollment.provider_context(
            {
                "flow_execution_id": "flow_execution_123456",
                "flow_id": "setup-flow",
                "redirect_uri": "http://127.0.0.1:43123/callback",
                "client_marker": "native-client",
                "scope": ["nexus:link"],
                "resource": ["https://union-nexus-mcp.vercel.app/mcp"],
            }
        )
        self.assertEqual(context["scope"], "nexus:link")
        self.assertEqual(
            context["resource"], "https://union-nexus-mcp.vercel.app/mcp"
        )

        for name, value in (
            ("scope", []),
            ("scope", ["nexus:link", "nexus:read"]),
            ("scope", [["nexus:link"]]),
            ("scope", [1]),
            ("scope", ["nexus:read"]),
            ("resource", []),
            (
                "resource",
                [
                    "https://union-nexus-mcp.vercel.app/mcp",
                    "https://evil.example/mcp",
                ],
            ),
            ("resource", [["https://union-nexus-mcp.vercel.app/mcp"]]),
            ("resource", [1]),
            ("resource", ["https://evil.example/mcp"]),
        ):
            with self.subTest(name=name, value=value), self.assertRaisesRegex(
                VaultError, "provider context"
            ):
                enrollment.provider_context({**context, name: value})

    def test_enrollment_rejects_invalid_context_and_connector_signature(self):
        enrollment = DescopeEnrollment(
            config(
                self_service_enabled=True,
                setup_flow_id="setup-flow",
                connector_key="connector-key-that-is-at-least-32-bytes",
                identity_key="identity-key-that-is-at-least-32-bytes",
            )
        )
        body = b'{"provider":"attested"}'
        signature = base64.b64encode(
            hmac.new(
                enrollment.config.connector_key.encode(), body, hashlib.sha256
            ).digest()
        ).decode()
        enrollment.verify_connector_signature(body, signature)
        with self.assertRaisesRegex(VaultError, "signature"):
            enrollment.verify_connector_signature(body + b" ", signature)
        with self.assertRaisesRegex(VaultError, "signature"):
            enrollment.verify_connector_signature(body, "\u2603")

        base_context = {
            "flow_execution_id": "flow_execution_123456",
            "flow_id": "setup-flow",
            "redirect_uri": "http://127.0.0.1:43123/callback",
            "client_marker": "native-client",
            "scope": "nexus:link",
            "resource": "https://union-nexus-mcp.vercel.app/mcp",
        }
        for name, value in (
            ("flow_id", "other-flow"),
            ("client_marker", "other-client"),
            ("redirect_uri", "https://evil.example/callback"),
            ("redirect_uri", "http://[invalid:43123/callback"),
            ("redirect_uri", "http://127.0.0.1:0/callback"),
            ("scope", "nexus:read"),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(
                VaultError, "provider context"
            ):
                enrollment.provider_context({**base_context, name: value})

    def test_owner_override_preserves_login_but_not_public_identity(self):
        enrollment = DescopeEnrollment(
            config(
                self_service_enabled=True,
                identity_key="identity-key-that-is-at-least-32-bytes",
                identity_overrides={303: "existing-owner-login"},
            )
        )
        self.assertEqual(enrollment.login_id(303), "existing-owner-login")
        self.assertRegex(
            enrollment.identity_for_user_id(303), r"^[A-Za-z0-9_-]{43}$"
        )

    def test_store_fetch_and_delete_use_exact_user_and_connection(self):
        opener = Opener(
            [
                b"{}",
                json.dumps(
                    {
                        "token": {
                            "appId": "union-nexus",
                            "userId": "owner",
                            "accessToken": "a" * 32,
                        }
                    }
                ).encode(),
                b"{}",
            ]
        )
        vault = DescopeCredentialVault(config(), opener)
        vault.store("owner", "a" * 32)
        self.assertEqual(vault.fetch("owner"), "a" * 32)
        vault.delete("owner")

        store_request = opener.requests[0][0]
        self.assertEqual(
            json.loads(store_request.data),
            {
                "appId": "union-nexus",
                "userId": "owner",
                "apiKey": "a" * 32,
            },
        )
        self.assertEqual(
            store_request.headers["Authorization"],
            "Bearer project:management",
        )
        self.assertEqual(store_request.headers["User-agent"], APP_USER_AGENT)
        self.assertEqual(opener.requests[1][0].full_url,
            "https://api.descope.com/v1/mgmt/outbound/app/user/token/latest")
        self.assertIn("appId=union-nexus&userId=owner", opener.requests[2][0].full_url)

    def test_fetch_rejects_cross_user_cross_app_and_invalid_credentials(self):
        payloads = [
            {"appId": "other", "userId": "owner", "accessToken": "a" * 32},
            {"appId": "union-nexus", "userId": "friend", "accessToken": "a" * 32},
            {"appId": "union-nexus", "userId": "owner", "accessToken": "short"},
        ]
        for token in payloads:
            with self.subTest(token=token):
                vault = DescopeCredentialVault(
                    config(),
                    Opener([json.dumps({"token": token}).encode()]),
                )
                with self.assertRaises(VaultError):
                    vault.fetch("owner")

    def test_vault_refuses_uninvited_subjects_and_invalid_uploads(self):
        opener = Opener([])
        vault = DescopeCredentialVault(config(), opener)
        for operation in (
            lambda: vault.store("uninvited", "a" * 32),
            lambda: vault.fetch("uninvited"),
            lambda: vault.delete("uninvited"),
            lambda: vault.store("owner", "short"),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(VaultError):
                    operation()
        self.assertEqual(opener.requests, [])

    def test_provider_failures_do_not_expose_secrets(self):
        from urllib.error import HTTPError

        missing = DescopeCredentialVault(
            config(),
            Opener([HTTPError("https://api.descope.com", 404, "secret", {}, None)]),
        )
        with self.assertRaises(CredentialNotLinked):
            missing.fetch("owner")
        rejected = DescopeCredentialVault(
            config(),
            Opener([HTTPError("https://api.descope.com", 500, "secret", {}, None)]),
        )
        with self.assertRaisesRegex(VaultError, "rejected") as error:
            rejected.store("owner", "a" * 32)
        self.assertNotIn("secret", str(error.exception))
