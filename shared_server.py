"""Authenticated stateless HTTP entry point for the shared Nexus MCP."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode

from anyio import to_thread
from fastmcp.server.auth.providers.descope import DescopeProvider
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware, MiddlewareContext
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from hosted_credentials import (
    BROWSER_HANDOFF_TTL_SECONDS,
    READ_BINDING_CLAIM,
    CredentialNotLinked,
    DescopeEnrollment,
    DescopeCredentialVault,
    HostedCredentialConfig,
    VaultError,
)
from nexus_auth import (
    NexusCredentialError,
    validate_nexus_enrollment,
    validate_nexus_token,
)
from server import NexusError, _request_credentials, _shared_mode, mcp

PUBLIC_BASE_URL = "https://union-nexus-mcp.vercel.app"
MCP_PATH = "/mcp"
LINK_PATH = "/link"
HANDOFF_PATH = LINK_PATH + "/handoff"
BROWSER_CONTINUE_PATH = "/browser/continue"
BROWSER_CONSENT_PATH = "/browser/consent"
BROWSER_HANDOFF_COOKIE = "__Host-nexus-continue"
ENROLL_PATH = "/enroll"
ENROLL_CHALLENGE_PATH = ENROLL_PATH + "/challenge"
ENROLL_PROOF_PATH = ENROLL_PATH + "/proof"
ENROLL_VERIFY_PATH = ENROLL_PATH + "/verify"
RESOURCE_AUDIENCE = f"{PUBLIC_BASE_URL}{MCP_PATH}"
READ_SCOPE = "nexus:read"
LINK_SCOPE = "nexus:link"
DESCOPE_PROJECT_ID = "P3Jl0aRvt7UXBxEaLnG2xqKvOJcm"
DESCOPE_HANDOFF_HOST = "https://api.descope.com"
DESCOPE_CONFIG_URL = (
    "https://api.descope.com/v1/apps/agentic/"
    f"{DESCOPE_PROJECT_ID}/"
    "RS3Jl17cYiS1eRcpqkDAvevdebaKG/.well-known/openid-configuration"
)
DESCOPE_ISSUER = DESCOPE_CONFIG_URL.removesuffix(
    "/.well-known/openid-configuration"
)
SETUP_ISSUER = DESCOPE_ISSUER
SETUP_AUDIENCE = RESOURCE_AUDIENCE
DESCOPE_JWKS_URL = (
    f"https://api.descope.com/{DESCOPE_PROJECT_ID}/.well-known/jwks.json"
)
MAX_LINK_BODY_BYTES = 1024
MAX_ENROLL_BODY_BYTES = 8192
_vault: DescopeCredentialVault | None = None
_enrollment: DescopeEnrollment | None = None
_setup_token_verifier: JWTVerifier | None = None


def _validate_shared_environment() -> None:
    if not _shared_mode():
        raise RuntimeError("Shared HTTP entry point requires NEXUS_SHARED_MODE=1")
    if os.environ.get("NEXUS_TOKEN", "").strip() or os.environ.get(
        "NEXUS_CREDENTIAL_FILE", ""
    ).strip():
        raise RuntimeError("Shared HTTP entry point refuses owner credentials")


def _build_token_verifier(
    public_key: str | bytes | None = None, *,
    issuer: str = DESCOPE_ISSUER, audience: str = RESOURCE_AUDIENCE,
) -> JWTVerifier:
    key = {"public_key": public_key} if public_key else {"jwks_uri": DESCOPE_JWKS_URL}
    return JWTVerifier(
        **key,
        issuer=issuer,
        audience=audience,
        algorithm="RS256",
    )


async def _current_link_identity(request: Request) -> tuple[str, Any] | None:
    if _setup_token_verifier is not None:
        header = request.headers.get("authorization", "")
        scheme, _, credential = header.partition(" ")
        if scheme.lower() != "bearer" or not credential:
            return None
        token = await _setup_token_verifier.verify_token(credential)
    else:
        user = request.scope.get("user")
        token = user.access_token if isinstance(user, AuthenticatedUser) else None
    if token is None or LINK_SCOPE not in token.scopes:
        return None
    subject = token.claims.get("sub")
    if not isinstance(subject, str) or not subject:
        return None
    return subject, token


def _no_store(payload: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        payload,
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


async def _link_config(request: Request) -> JSONResponse:
    vault = _require_vault()
    oauth_base = SETUP_ISSUER.replace("/v1/apps/", "/oauth2/v1/apps/")
    config = {
        "issuer": SETUP_ISSUER,
        "authorization_endpoint": oauth_base + "/authorize",
        "token_endpoint": oauth_base + "/token",
        "client_id": vault.config.link_client_id,
        "resource": SETUP_AUDIENCE,
        "scope": LINK_SCOPE,
        "redirect_uri": "http://127.0.0.1/callback",
        "self_service": vault.config.self_service_enabled,
    }
    if vault.config.preview_setup_secret_sha256:
        config["preview_restricted"] = True
    if vault.config.browser_handoff_enabled:
        config["browser_handoff_url"] = PUBLIC_BASE_URL + BROWSER_CONTINUE_PATH
    return _no_store(config)


async def _link(request: Request) -> JSONResponse:
    vault = _require_vault()
    identity = await _current_link_identity(request)
    if identity is None:
        return _no_store({"error": "unauthorized"}, 401)
    subject, access_token = identity
    if access_token.claims.get("azp") != vault.config.link_client_id:
        return _no_store({"error": "unauthorized"}, 401)
    legacy_user_id = vault.expected_moodle_user_id(subject)
    claimed_identity = access_token.claims.get("nexus_identity")
    if claimed_identity is not None and (
        not isinstance(claimed_identity, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", claimed_identity)
    ):
        return _no_store({"error": "nexus_identity_mismatch"}, 403)
    if legacy_user_id is None and not vault.config.self_service_enabled:
        return _no_store({"error": "enrollment_required"}, 403)
    if legacy_user_id is None and claimed_identity is None:
        return _no_store({"error": "enrollment_required"}, 403)

    if request.method == "GET":
        return _no_store({"eligible": True})

    if request.method == "DELETE":
        try:
            await to_thread.run_sync(vault.delete, subject)
        except VaultError:
            return _no_store({"error": "credential_service_unavailable"}, 503)
        return _no_store({"linked": False})

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_LINK_BODY_BYTES:
            return _no_store({"error": "invalid_request"}, 413)
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _no_store({"error": "invalid_request"}, 400)
    nexus_token = payload.get("token") if isinstance(payload, dict) else None
    if not isinstance(nexus_token, str) or not re.fullmatch(
        r"[A-Za-z0-9]{16,128}", nexus_token
    ):
        return _no_store({"error": "invalid_request"}, 400)
    try:
        info = await to_thread.run_sync(
            lambda: validate_nexus_token(
                nexus_token, expected_user_id=legacy_user_id
            )
        )
        if claimed_identity is not None:
            if _enrollment is None:
                return _no_store({"error": "nexus_identity_mismatch"}, 403)
            try:
                expected_identity = _enrollment.identity_for_user_id(info["userid"])
            except VaultError:
                return _no_store({"error": "nexus_identity_mismatch"}, 403)
            if not secrets.compare_digest(claimed_identity, expected_identity):
                return _no_store({"error": "nexus_identity_mismatch"}, 403)
        await to_thread.run_sync(vault.store, subject, nexus_token)
    except NexusCredentialError:
        return _no_store({"error": "nexus_identity_mismatch"}, 403)
    except VaultError:
        return _no_store({"error": "credential_service_unavailable"}, 503)
    return _no_store({"linked": True})


async def _browser_handoff(request: Request) -> JSONResponse:
    vault = _require_vault()
    enrollment = _enrollment
    identity = await _current_link_identity(request)
    if identity is None:
        return _no_store({"error": "unauthorized"}, 401)
    subject, access_token = identity
    claimed_identity = access_token.claims.get("nexus_identity")
    if (
        not vault.config.browser_handoff_enabled
        or enrollment is None
        or access_token.claims.get("azp") != vault.config.link_client_id
        or not isinstance(claimed_identity, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", claimed_identity)
        or not vault.subject_allowed(subject)
    ):
        return _no_store({"error": "unauthorized"}, 401)
    try:
        nexus_token = await to_thread.run_sync(vault.fetch, subject)
        info = await to_thread.run_sync(
            lambda: validate_nexus_token(nexus_token, expected_user_id=None)
        )
        moodle_user_id = info["userid"]
        expected_identity = enrollment.identity_for_user_id(moodle_user_id)
        if not secrets.compare_digest(claimed_identity, expected_identity):
            return _no_store({"error": "nexus_identity_mismatch"}, 403)
        read_binding = (
            enrollment.read_binding(subject) if vault.config.chatgpt_self_service else None
        )
        token = await to_thread.run_sync(
            lambda: vault.browser_handoff_token(
                enrollment.login_id(moodle_user_id), read_binding=read_binding
            )
        )
    except CredentialNotLinked:
        return _no_store({"error": "enrollment_required"}, 403)
    except NexusCredentialError:
        return _no_store({"error": "nexus_identity_mismatch"}, 403)
    except (KeyError, TypeError, VaultError):
        return _no_store({"error": "credential_service_unavailable"}, 503)
    return _no_store({"token": token})


def _browser_handoff_token(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9._~-]{32,512}", value))


async def _browser_continue(request: Request) -> Response:
    config = _require_vault().config
    if not config.browser_handoff_enabled:
        return _no_store({"error": "not_found"}, 404)
    if request.method == "POST":
        if request.headers.get("origin") != PUBLIC_BASE_URL:
            return _no_store({"error": "forbidden"}, 403)
        parsed = await _read_json_body(request, MAX_LINK_BODY_BYTES)
        token = parsed[1].get("token") if parsed else None
        if not _browser_handoff_token(token):
            return _no_store({"error": "invalid_request"}, 400)
        response = _no_store({"ready": True})
        response.set_cookie(
            BROWSER_HANDOFF_COOKIE, token, max_age=BROWSER_HANDOFF_TTL_SECONDS,
            secure=True, httponly=True, samesite="lax",
        )
        return response

    if request.headers.get("sec-fetch-site") not in (None, "none", "same-origin"):
        return _no_store({"error": "forbidden"}, 403)
    nonce = secrets.token_urlsafe(24)
    destination = json.dumps(config.browser_handoff_plugin_url)
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><meta charset="utf-8">
<title>Connect Union Nexus</title><main><h1>Connect Union Nexus</h1>
<p id="status" role="status">Preparing your ChatGPT connection…</p></main>
<script nonce="{nonce}">
const token = new URLSearchParams(location.hash.slice(1)).get('t');
history.replaceState(null, '', location.pathname);
(async () => {{
  try {{
    if (!token) throw Error();
    const response = await fetch(location.pathname, {{method: 'POST',
      headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{token}})}});
    if (!response.ok) throw Error();
    location.replace({destination});
  }} catch {{ document.getElementById('status').textContent =
    'Nexus setup could not continue. Return to the launcher to retry.'; }}
}})();
</script></html>""",
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}'; connect-src 'self'; "
                "base-uri 'none'; frame-ancestors 'none'"
            ),
        },
    )


async def _browser_consent(request: Request) -> Response:
    config = _require_vault().config
    if not config.browser_handoff_enabled:
        return _no_store({"error": "not_found"}, 404)
    keys = {
        "application_scopes", "oidc_error_redirect_uri", "oidc_resource",
        "third_party_app_id", "third_party_app_state_id",
    }
    query = request.query_params
    callback = query.get("oidc_error_redirect_uri", "")
    app_id = query.get("third_party_app_id", "")
    scopes = set(query.get("application_scopes", "").split())
    if (
        len(request.url.query) > 4096
        or any(len(query.getlist(key)) != 1 for key in keys)
        or not re.fullmatch(r"TPA[A-Za-z0-9_-]{16,128}", app_id)
        or (not config.chatgpt_self_service and app_id != config.browser_handoff_app_id)
        or query.get("oidc_resource") != RESOURCE_AUDIENCE
        or READ_SCOPE not in scopes or not scopes <= {READ_SCOPE, "offline_access"}
        or not re.fullmatch(r"s-[A-Za-z0-9_-]{24,128}", query.get("third_party_app_state_id", ""))
        or not re.fullmatch(r"https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]{4,128}", callback)
    ):
        return _no_store({"error": "invalid_oauth_request"}, 400)
    params = {key: query[key] for key in sorted(keys)}
    params["flow"] = config.browser_handoff_flow_id
    token = request.cookies.get(BROWSER_HANDOFF_COOKIE)
    if config.chatgpt_self_service and not _browser_handoff_token(token):
        return HTMLResponse(
            "<!doctype html><html lang='en'><meta charset='utf-8'>"
            "<title>Connect Union Nexus</title><main><h1>Connect Union Nexus</h1>"
            "<p>Start Nexus setup in your terminal. After Union sign-in, "
            "return to ChatGPT and select Connect for Union Nexus.</p></main>",
            status_code=400,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
                "Referrer-Policy": "no-referrer",
            },
        )
    if _browser_handoff_token(token):
        params["t"] = token
    target = f"{DESCOPE_HANDOFF_HOST}/login/{config.project_id}?{urlencode(params)}"
    response = RedirectResponse(target, status_code=303, headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    })
    response.delete_cookie(BROWSER_HANDOFF_COOKIE, secure=True, httponly=True, samesite="lax")
    return response


async def _read_json_body(
    request: Request, maximum: int
) -> tuple[bytes, dict[str, Any]] | None:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > maximum:
            return None
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return bytes(body), payload


async def _enroll_challenge(request: Request) -> JSONResponse:
    try:
        enrollment = _require_enrollment()
    except RuntimeError:
        return _no_store({"error": "not_found"}, 404)
    parsed = await _read_json_body(request, MAX_ENROLL_BODY_BYTES)
    if parsed is None:
        return _no_store({"error": "invalid_request"}, 400)
    raw, payload = parsed
    try:
        enrollment.verify_connector_signature(
            raw, request.headers.get("x-descope-webhook-s256", "")
        )
    except VaultError:
        return _no_store({"error": "unauthorized"}, 401)
    try:
        context = enrollment.provider_context(payload)
        challenge = enrollment.issue_challenge(context)
    except VaultError:
        return _no_store({"error": "invalid_provider_context"}, 403)
    return _no_store({"challenge": challenge})


async def _enroll_proof(request: Request) -> JSONResponse:
    try:
        enrollment = _require_enrollment()
    except RuntimeError:
        return _no_store({"error": "not_found"}, 404)
    parsed = await _read_json_body(request, MAX_ENROLL_BODY_BYTES)
    if parsed is None:
        return _no_store({"error": "invalid_request"}, 400)
    _, payload = parsed
    challenge = payload.get("challenge")
    nexus_token = payload.get("token")
    if (
        not isinstance(challenge, str)
        or len(challenge) > 4096
        or not isinstance(nexus_token, str)
        or not re.fullmatch(r"[A-Za-z0-9]{16,128}", nexus_token)
    ):
        return _no_store({"error": "invalid_request"}, 400)
    preview_secret = enrollment.config.preview_setup_secret_sha256
    if preview_secret:
        preview_code = payload.get("preview_setup_code")
        supplied_digest = (
            hashlib.sha256(preview_code.encode()).hexdigest()
            if isinstance(preview_code, str)
            else ""
        )
        if not secrets.compare_digest(supplied_digest, preview_secret):
            return _no_store({"error": "preview_access_denied"}, 403)
    try:
        enrollment.validate_challenge(challenge)
    except VaultError:
        return _no_store({"error": "invalid_challenge"}, 403)
    try:
        identity = await to_thread.run_sync(
            lambda: validate_nexus_enrollment(nexus_token)
        )
        proof = await to_thread.run_sync(
            enrollment.issue_proof, challenge, identity["userid"]
        )
    except NexusCredentialError:
        return _no_store({"error": "nexus_identity_invalid"}, 403)
    except VaultError:
        return _no_store({"error": "invalid_challenge"}, 403)
    return _no_store({"proof": proof})


async def _enroll_verify(request: Request) -> JSONResponse:
    try:
        enrollment = _require_enrollment()
    except RuntimeError:
        return _no_store({"error": "not_found"}, 404)
    parsed = await _read_json_body(request, MAX_ENROLL_BODY_BYTES)
    if parsed is None:
        return _no_store({"error": "invalid_request"}, 400)
    raw, payload = parsed
    try:
        enrollment.verify_connector_signature(
            raw, request.headers.get("x-descope-webhook-s256", "")
        )
    except VaultError:
        return _no_store({"error": "unauthorized"}, 401)
    proof = payload.get("proof")
    if not isinstance(proof, str) or len(proof) > 4096:
        return _no_store({"error": "invalid_request"}, 400)
    try:
        context = enrollment.provider_context(payload)
        identity = enrollment.verify_proof(proof, context)
    except VaultError:
        return _no_store({"error": "invalid_proof"}, 403)
    return _no_store(identity)


def _require_vault() -> DescopeCredentialVault:
    if _vault is None:
        raise RuntimeError("Hosted credential vault is not configured")
    return _vault


def _require_enrollment() -> DescopeEnrollment:
    if _enrollment is None or not _enrollment.config.self_service_enabled:
        raise RuntimeError("Self-service enrollment is not configured")
    return _enrollment


class _NexusCredentialMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: Callable[[MiddlewareContext[Any]], Awaitable[Any]],
    ) -> Any:
        access_token = get_access_token()
        subject = access_token.claims.get("sub") if access_token else None
        vault = _require_vault()
        if not isinstance(subject, str) or not vault.subject_allowed(subject):
            raise NexusError("Nexus access is unavailable for this account")
        if vault.config.chatgpt_self_service:
            read_binding = access_token.claims.get(READ_BINDING_CLAIM)
            if (
                not isinstance(read_binding, str)
                or not re.fullmatch(r"[0-9a-f]{64}", read_binding)
                or LINK_SCOPE in access_token.scopes
                or not secrets.compare_digest(
                    read_binding, _require_enrollment().read_binding(subject)
                )
            ):
                raise NexusError("Nexus connector needs authorization. Run nexus-mcp link")
        try:
            nexus_token = await to_thread.run_sync(vault.fetch, subject)
        except CredentialNotLinked:
            raise NexusError("Nexus account is not linked; run nexus-mcp link") from None
        except VaultError:
            raise NexusError("Nexus credential service is unavailable") from None
        with _request_credentials(nexus_token):
            return await call_next(context)


mcp.add_middleware(_NexusCredentialMiddleware())


def build_shared_app(
    token_verifier: JWTVerifier | None = None,
    vault: DescopeCredentialVault | None = None,
    *,
    setup_token_verifier: JWTVerifier | None = None,
):
    """Build the protected HTTP app and per-user credential boundary."""
    global _vault, _enrollment, _setup_token_verifier
    _validate_shared_environment()
    _vault = vault or DescopeCredentialVault(HostedCredentialConfig.from_environment())
    _enrollment = DescopeEnrollment(_vault.config, SETUP_AUDIENCE)
    _setup_token_verifier = setup_token_verifier
    if _setup_token_verifier is None and (
        SETUP_ISSUER != DESCOPE_ISSUER or SETUP_AUDIENCE != RESOURCE_AUDIENCE
    ):
        _setup_token_verifier = _build_token_verifier(
            issuer=SETUP_ISSUER, audience=SETUP_AUDIENCE
        )
    if _vault.config.project_id != DESCOPE_PROJECT_ID:
        raise RuntimeError("NEXUS_DESCOPE_PROJECT_ID does not match the OAuth issuer")
    provider = DescopeProvider(
        base_url=PUBLIC_BASE_URL,
        config_url=DESCOPE_CONFIG_URL,
        required_scopes=[READ_SCOPE],
        scopes_supported=[READ_SCOPE, "offline_access"],
        resource_name="Union Nexus",
        token_verifier=token_verifier or _build_token_verifier(),
    )
    # DescopeProvider derives enforcement from a custom verifier. This verifier is
    # shared with /link, so keep verification scope-neutral and protect MCP here.
    provider.required_scopes = [READ_SCOPE]
    mcp.auth = provider
    app = mcp.http_app(path=MCP_PATH, stateless_http=True)
    app.router.routes.extend(
        [
            Route(LINK_PATH + "/config", _link_config, methods=["GET"]),
            Route(LINK_PATH, _link, methods=["GET", "PUT", "DELETE"]),
            Route(HANDOFF_PATH, _browser_handoff, methods=["POST"]),
            Route(BROWSER_CONTINUE_PATH, _browser_continue, methods=["GET", "POST"]),
            Route(BROWSER_CONSENT_PATH, _browser_consent, methods=["GET"]),
            Route(ENROLL_CHALLENGE_PATH, _enroll_challenge, methods=["POST"]),
            Route(ENROLL_PROOF_PATH, _enroll_proof, methods=["POST"]),
            Route(ENROLL_VERIFY_PATH, _enroll_verify, methods=["POST"]),
        ]
    )
    return app


app = build_shared_app()
