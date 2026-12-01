"""Descope-backed per-user Nexus credential storage for the hosted MCP."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from nexus_auth import APP_USER_AGENT


REQUEST_TIMEOUT_SECONDS = 15
MAX_RESPONSE_BYTES = 1_000_000
ENROLLMENT_ASSERTION_TTL_SECONDS = 300
ENROLLMENT_CLOCK_SKEW_SECONDS = 30
BROWSER_HANDOFF_TTL_SECONDS = 300
READ_BINDING_CLAIM = "nexus_read_binding"


class VaultError(RuntimeError):
    """Credential storage failed without exposing a credential or provider response."""


class CredentialNotLinked(VaultError):
    """The authenticated user has not linked a Nexus credential."""


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise VaultError("Credential service redirected a secret-bearing request")


@dataclass(frozen=True)
class HostedCredentialConfig:
    project_id: str
    management_key: str
    connection_id: str
    link_client_id: str
    allowed_links: dict[str, int]
    self_service_enabled: bool = False
    setup_flow_id: str = ""
    connector_key: str = ""
    identity_overrides: dict[int, str] | None = None
    identity_key: str = ""
    preview_setup_secret_sha256: str = ""
    preview_owner_subject_sha256: str = ""
    browser_handoff_key: str = ""
    browser_handoff_flow_id: str = ""
    browser_handoff_app_id: str = ""
    browser_handoff_plugin_url: str = "https://chatgpt.com/plugins"
    chatgpt_self_service: bool = False
    base_url: str = "https://api.descope.com"

    @property
    def browser_handoff_enabled(self) -> bool:
        return bool(
            self.browser_handoff_key and self.browser_handoff_flow_id
            and (
                self.chatgpt_self_service
                or (self.browser_handoff_app_id and self.preview_setup_secret_sha256)
            )
        )

    @classmethod
    def from_environment(cls) -> "HostedCredentialConfig":
        names = (
            "NEXUS_DESCOPE_PROJECT_ID",
            "NEXUS_DESCOPE_OUTBOUND_KEY",
            "NEXUS_CONNECTION_ID",
            "NEXUS_LINK_CLIENT_ID",
            "NEXUS_ALLOWED_LINKS",
        )
        values = {name: os.environ.get(name, "").strip() for name in names}
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise RuntimeError(
                "Hosted credential configuration is incomplete: " + ", ".join(missing)
            )
        self_service_enabled = os.environ.get("NEXUS_SELF_SERVICE_ENABLED", "") == "1"
        try:
            raw_links = json.loads(values["NEXUS_ALLOWED_LINKS"])
        except json.JSONDecodeError:
            raise RuntimeError("NEXUS_ALLOWED_LINKS must be valid JSON") from None
        if (
            not isinstance(raw_links, dict)
            or (not raw_links and not self_service_enabled)
            or any(
                not isinstance(subject, str)
                or not subject.strip()
                or subject != subject.strip()
                or type(user_id) is not int
                or user_id <= 0
                for subject, user_id in raw_links.items()
            )
            or len(set(raw_links.values())) != len(raw_links)
        ):
            raise RuntimeError(
                "NEXUS_ALLOWED_LINKS must map Descope subjects to unique positive Moodle user IDs"
            )
        setup_flow_id = os.environ.get("NEXUS_SETUP_FLOW_ID", "").strip()
        connector_key = os.environ.get("NEXUS_DESCOPE_CONNECTOR_KEY", "").strip()
        identity_key = os.environ.get("NEXUS_IDENTITY_KEY", "").strip()
        preview_setup_secret_sha256 = os.environ.get(
            "NEXUS_PREVIEW_SETUP_SECRET_SHA256", ""
        ).strip()
        preview_owner_subject_sha256 = os.environ.get(
            "NEXUS_STAGE_OWNER_SUBJECT_SHA256", ""
        ).strip()
        browser_handoff_key = os.environ.get(
            "NEXUS_DESCOPE_HANDOFF_KEY", ""
        ).strip()
        browser_handoff_flow_id = os.environ.get(
            "NEXUS_BROWSER_HANDOFF_FLOW_ID", ""
        ).strip()
        browser_handoff_app_id = os.environ.get("NEXUS_BROWSER_HANDOFF_APP_ID", "").strip()
        browser_handoff_plugin_url = os.environ.get(
            "NEXUS_BROWSER_HANDOFF_PLUGIN_URL", "https://chatgpt.com/plugins"
        ).strip()
        chatgpt_self_service = os.environ.get("NEXUS_CHATGPT_SELF_SERVICE") == "1"
        try:
            raw_overrides = json.loads(
                os.environ.get("NEXUS_IDENTITY_OVERRIDES", "{}")
            )
            identity_overrides = {
                int(user_id): login_id for user_id, login_id in raw_overrides.items()
            }
        except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
            raise RuntimeError("NEXUS_IDENTITY_OVERRIDES must be valid JSON") from None
        if any(
            user_id <= 0
            or not isinstance(login_id, str)
            or not login_id.strip()
            or login_id != login_id.strip()
            or len(login_id) > 255
            for user_id, login_id in identity_overrides.items()
        ):
            raise RuntimeError("NEXUS_IDENTITY_OVERRIDES is invalid")
        if len(set(identity_overrides.values())) != len(identity_overrides):
            raise RuntimeError("NEXUS_IDENTITY_OVERRIDES login IDs must be unique")
        if self_service_enabled and (
            not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", setup_flow_id)
            or len(connector_key) < 32
            or len(identity_key) < 32
        ):
            raise RuntimeError("Self-service enrollment configuration is incomplete")
        if preview_setup_secret_sha256 and not re.fullmatch(
            r"[0-9a-f]{64}", preview_setup_secret_sha256
        ):
            raise RuntimeError(
                "NEXUS_PREVIEW_SETUP_SECRET_SHA256 must be 64 lowercase hex characters"
            )
        if preview_owner_subject_sha256 and (
            not preview_setup_secret_sha256
            or not re.fullmatch(r"[0-9a-f]{64}", preview_owner_subject_sha256)
        ):
            raise RuntimeError("The preview owner digest requires a restricted preview")
        if (
            (browser_handoff_key or browser_handoff_flow_id or browser_handoff_app_id
             or chatgpt_self_service)
            and (
                not self_service_enabled
                or len(browser_handoff_key) < 32
                or not re.fullmatch(
                    r"[A-Za-z0-9_-]{8,128}", browser_handoff_flow_id
                )
                or not re.fullmatch(
                    r"https://chatgpt\.com/plugins(?:/plugin_[A-Za-z0-9_-]+)?",
                    browser_handoff_plugin_url,
                )
            )
        ):
            raise RuntimeError("Browser handoff configuration is incomplete")
        if chatgpt_self_service:
            if (preview_setup_secret_sha256 or preview_owner_subject_sha256
                or browser_handoff_app_id
                or browser_handoff_plugin_url != "https://chatgpt.com/plugins"):
                raise RuntimeError("ChatGPT self-service cannot use private preview gates")
        elif browser_handoff_key and (
            not preview_setup_secret_sha256
            or not re.fullmatch(r"TPA[A-Za-z0-9_-]{16,128}", browser_handoff_app_id)
        ):
            raise RuntimeError("Browser handoff configuration is incomplete")
        return cls(
            project_id=values["NEXUS_DESCOPE_PROJECT_ID"],
            management_key=values["NEXUS_DESCOPE_OUTBOUND_KEY"],
            connection_id=values["NEXUS_CONNECTION_ID"],
            link_client_id=values["NEXUS_LINK_CLIENT_ID"],
            allowed_links={key.strip(): value for key, value in raw_links.items()},
            self_service_enabled=self_service_enabled,
            setup_flow_id=setup_flow_id,
            connector_key=connector_key,
            identity_overrides=identity_overrides,
            identity_key=identity_key,
            preview_setup_secret_sha256=preview_setup_secret_sha256,
            preview_owner_subject_sha256=preview_owner_subject_sha256,
            browser_handoff_key=browser_handoff_key,
            browser_handoff_flow_id=browser_handoff_flow_id,
            browser_handoff_app_id=browser_handoff_app_id,
            browser_handoff_plugin_url=browser_handoff_plugin_url,
            chatgpt_self_service=chatgpt_self_service,
        )


class DescopeCredentialVault:
    def __init__(self, config: HostedCredentialConfig, opener=None) -> None:  # noqa: ANN001
        self.config = config
        self.opener = opener or build_opener(_NoRedirects())

    def expected_moodle_user_id(self, subject: str) -> int | None:
        return self.config.allowed_links.get(subject)

    def subject_allowed(self, subject: str) -> bool:
        owner = self.config.preview_owner_subject_sha256
        if owner:
            return bool(re.fullmatch(r"U[A-Za-z0-9]{16,64}", subject)) and secrets_compare(
                hashlib.sha256(subject.encode()).hexdigest(), owner
            )
        return subject in self.config.allowed_links or (
            self.config.self_service_enabled
            and re.fullmatch(r"U[A-Za-z0-9]{16,64}", subject) is not None
        )

    def store(self, subject: str, nexus_token: str) -> None:
        self._require_invited_subject(subject)
        if not re.fullmatch(r"[A-Za-z0-9]{16,128}", nexus_token):
            raise VaultError("Refusing to store an invalid Nexus credential")
        self._request(
            "/v1/mgmt/outbound/app/user/apikey/upload",
            {
                "appId": self.config.connection_id,
                "userId": subject,
                "apiKey": nexus_token,
            },
        )

    def delete(self, subject: str) -> None:
        self._require_invited_subject(subject)
        query = urlencode(
            {"appId": self.config.connection_id, "userId": subject}
        )
        self._request(
            f"/v1/mgmt/outbound/user/tokens?{query}",
            None,
            method="DELETE",
        )

    def fetch(self, subject: str) -> str:
        self._require_invited_subject(subject)
        payload = self._request(
            "/v1/mgmt/outbound/app/user/token/latest",
            {
                "appId": self.config.connection_id,
                "userId": subject,
                "options": {
                    "withRefreshToken": False,
                    "forceRefresh": False,
                },
            },
            missing_is_unlinked=True,
        )
        token = payload.get("token") if isinstance(payload, dict) else None
        if (
            not isinstance(token, dict)
            or token.get("appId") != self.config.connection_id
            or token.get("userId") != subject
        ):
            raise VaultError("Credential service returned an invalid response")
        value = token.get("accessToken") or token.get("apiKey")
        if not isinstance(value, str) or not re.fullmatch(
            r"[A-Za-z0-9]{16,128}", value
        ):
            raise VaultError("Credential service returned an invalid credential")
        return value

    def browser_handoff_token(
        self, login_id: str, *, read_binding: str | None = None
    ) -> str:
        if (
            not self.config.browser_handoff_enabled
            or not isinstance(login_id, str)
            or not login_id
            or len(login_id) > 255
            or (self.config.chatgpt_self_service and not read_binding)
        ):
            raise VaultError("Browser handoff is unavailable")
        payload = self._request(
            "/v1/mgmt/user/signin/embeddedlink",
            {
                "loginId": login_id,
                "customClaims": {READ_BINDING_CLAIM: read_binding} if read_binding else {},
                "timeout": BROWSER_HANDOFF_TTL_SECONDS,
            },
            management_key=self.config.browser_handoff_key,
        )
        token = payload.get("token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not re.fullmatch(
            r"[A-Za-z0-9._~-]{32,4096}", token
        ):
            raise VaultError("Credential service returned an invalid handoff")
        return token

    def _require_invited_subject(self, subject: str) -> None:
        if not self.subject_allowed(subject):
            raise VaultError("Credential access is unavailable for this account")

    def _request(
        self,
        path: str,
        payload: dict[str, Any] | None,
        *,
        method: str = "POST",
        missing_is_unlinked: bool = False,
        management_key: str | None = None,
    ) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload).encode()
        request = Request(
            self.config.base_url + path,
            data=body,
            method=method,
            headers={
                "Authorization": (
                    f"Bearer {self.config.project_id}:"
                    f"{management_key or self.config.management_key}"
                ),
                "Accept": "application/json",
                "Cache-Control": "no-store",
                "User-Agent": APP_USER_AGENT,
                **({"Content-Type": "application/json"} if body is not None else {}),
            },
        )
        try:
            with self.opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            try:
                if missing_is_unlinked and error.code == 404:
                    raise CredentialNotLinked("Nexus account is not linked") from None
                raise VaultError("Credential service rejected the request") from None
            finally:
                error.close()
        except (URLError, OSError, VaultError):
            raise VaultError("Credential service is unavailable") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise VaultError("Credential service returned an oversized response")
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise VaultError("Credential service returned an invalid response") from None
        if not isinstance(value, dict):
            raise VaultError("Credential service returned an invalid response")
        return value


class DescopeEnrollment:
    """Bind a Nexus identity to one provider-attested OAuth flow execution."""

    def __init__(
        self,
        config: HostedCredentialConfig,
        setup_resource: str = "https://union-nexus-mcp.vercel.app/mcp",
    ) -> None:
        self.config = config
        self.setup_resource = setup_resource

    def identity_for_user_id(self, moodle_user_id: int) -> str:
        if len(self.config.identity_key) < 32:
            raise VaultError("Self-service identity configuration is unavailable")
        identity = f"https://nexus.union.edu|{moodle_user_id}".encode()
        digest = hmac.new(
            self.config.identity_key.encode(), identity, hashlib.sha256
        ).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    def read_binding(self, subject: str) -> str:
        return hmac.new(
            self.config.identity_key.encode(),
            f"nexus:read|{self.config.project_id}|{subject}".encode(),
            hashlib.sha256,
        ).hexdigest()

    def login_id(self, moodle_user_id: int) -> str:
        overrides = self.config.identity_overrides or {}
        if moodle_user_id in overrides:
            return overrides[moodle_user_id]
        return f"nexus:{self.identity_for_user_id(moodle_user_id)}"

    def verify_connector_signature(self, body: bytes, signature: str) -> None:
        if len(self.config.connector_key) < 32:
            raise VaultError("Self-service connector configuration is unavailable")
        expected = base64.b64encode(
            hmac.new(self.config.connector_key.encode(), body, hashlib.sha256).digest()
        ).decode()
        if not signature or not secrets_compare(signature, expected):
            raise VaultError("Enrollment connector signature is invalid")

    def provider_context(self, payload: dict[str, Any]) -> dict[str, str]:
        context = {
            name: payload.get(name)
            for name in (
                "flow_execution_id",
                "flow_id",
                "redirect_uri",
                "client_marker",
                "scope",
                "resource",
            )
        }
        for name in ("scope", "resource"):
            value = context[name]
            if (
                isinstance(value, list)
                and len(value) == 1
                and isinstance(value[0], str)
            ):
                context[name] = value[0]
        if (
            not self.config.self_service_enabled
            or not isinstance(context["flow_execution_id"], str)
            or not re.fullmatch(
                r"[A-Za-z0-9_-]{16,128}", context["flow_execution_id"]
            )
            or context["flow_id"] != self.config.setup_flow_id
            or context["client_marker"] != self.config.link_client_id
            or context["scope"] != "nexus:link"
            or context["resource"] != self.setup_resource
            or not self._valid_loopback_redirect(context["redirect_uri"])
        ):
            raise VaultError("Enrollment provider context is invalid")
        return context  # type: ignore[return-value]

    def issue_challenge(
        self, context: dict[str, str], *, now: int | None = None
    ) -> str:
        return self._encode_assertion("challenge", context, now=now)

    def issue_proof(
        self,
        challenge: str,
        moodle_user_id: int,
        *,
        now: int | None = None,
    ) -> str:
        claims = self.validate_challenge(challenge, now=now)
        context = {name: claims[name] for name in self._context_names()}
        return self._encode_assertion(
            "proof",
            context,
            {
                "external_id": self.login_id(moodle_user_id),
                "nexus_identity": self.identity_for_user_id(moodle_user_id),
            },
            now=now,
        )

    def validate_challenge(
        self, challenge: str, *, now: int | None = None
    ) -> dict[str, Any]:
        return self._decode_assertion(challenge, "challenge", now=now)

    def verify_proof(
        self,
        proof: str,
        context: dict[str, str],
        *,
        now: int | None = None,
    ) -> dict[str, str]:
        claims = self._decode_assertion(proof, "proof", now=now)
        if any(
            not secrets_compare(claims.get(name), value)
            for name, value in context.items()
        ):
            raise VaultError("Enrollment proof does not match this OAuth request")
        external_id = claims.get("external_id")
        nexus_identity = claims.get("nexus_identity")
        if (
            not isinstance(external_id, str)
            or not external_id
            or len(external_id) > 255
            or not isinstance(nexus_identity, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", nexus_identity)
        ):
            raise VaultError("Enrollment proof identity is invalid")
        return {
            "external_id": external_id,
            "nexus_identity": nexus_identity,
        }

    def _encode_assertion(
        self,
        kind: str,
        context: dict[str, str],
        extra: dict[str, str] | None = None,
        *,
        now: int | None = None,
    ) -> str:
        issued_at = int(time.time()) if now is None else now
        claims: dict[str, Any] = {
            "v": 1,
            "kind": kind,
            "iat": issued_at,
            "exp": issued_at + ENROLLMENT_ASSERTION_TTL_SECONDS,
            **context,
            **(extra or {}),
        }
        encoded = _b64url(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode())
        signature = _b64url(
            hmac.new(
                self.config.identity_key.encode(),
                f"nexus-enrollment:{kind}:{encoded}".encode(),
                hashlib.sha256,
            ).digest()
        )
        return f"{encoded}.{signature}"

    def _decode_assertion(
        self, assertion: str, kind: str, *, now: int | None = None
    ) -> dict[str, Any]:
        if len(self.config.identity_key) < 32 or not isinstance(assertion, str):
            raise VaultError("Enrollment assertion is invalid")
        try:
            encoded, signature = assertion.split(".", 1)
            expected = _b64url(
                hmac.new(
                    self.config.identity_key.encode(),
                    f"nexus-enrollment:{kind}:{encoded}".encode(),
                    hashlib.sha256,
                ).digest()
            )
            if not secrets_compare(signature, expected):
                raise ValueError
            claims = json.loads(_b64url_decode(encoded))
        except (binascii.Error, UnicodeDecodeError, ValueError, json.JSONDecodeError):
            raise VaultError("Enrollment assertion is invalid") from None
        current = int(time.time()) if now is None else now
        if (
            not isinstance(claims, dict)
            or claims.get("v") != 1
            or claims.get("kind") != kind
            or type(claims.get("iat")) is not int
            or type(claims.get("exp")) is not int
            or claims["iat"] > current + ENROLLMENT_CLOCK_SKEW_SECONDS
            or claims["exp"] <= current
            or claims["exp"] - claims["iat"] != ENROLLMENT_ASSERTION_TTL_SECONDS
            or any(not isinstance(claims.get(name), str) for name in self._context_names())
        ):
            raise VaultError("Enrollment assertion is invalid or expired")
        return claims

    @staticmethod
    def _context_names() -> tuple[str, ...]:
        return (
            "flow_execution_id",
            "flow_id",
            "redirect_uri",
            "client_marker",
            "scope",
            "resource",
        )

    @staticmethod
    def _valid_loopback_redirect(value: Any) -> bool:
        if not isinstance(value, str):
            return False
        try:
            parts = urlsplit(value)
            port = parts.port
        except ValueError:
            return False
        return (
            parts.scheme == "http"
            and parts.hostname == "127.0.0.1"
            and port is not None
            and 1 <= port <= 65535
            and parts.path == "/callback"
            and not parts.username
            and not parts.password
            and not parts.query
            and not parts.fragment
        )


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def secrets_compare(left: Any, right: Any) -> bool:
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    try:
        return hmac.compare_digest(left.encode("ascii"), right.encode("ascii"))
    except UnicodeEncodeError:
        return False
