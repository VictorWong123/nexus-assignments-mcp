"""Interactive Moodle mobile SSO; passwords stay in the Union login window."""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import webbrowser
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from nexus_auth import (
    APP_USER_AGENT,
    REQUIRED_FUNCTIONS,
    NexusCredentialError,
    validate_nexus_token,
)

SITE = "https://nexus.union.edu"
LAUNCH_PATH = "/admin/tool/mobile/launch.php"
LOGIN_TIMEOUT = 300
BLOCKED_CALLBACK_SCHEMES = {
    "about", "chrome", "chrome-extension", "data", "devtools", "file",
    "http", "https", "javascript", "view-source",
}
MAX_LAUNCH_HTML_CHARS = 1_000_000
HOSTED_BASE_URL = "https://union-nexus-mcp.vercel.app"
HOSTED_SETUP_RESOURCE = HOSTED_BASE_URL + "/mcp"
HOSTED_ISSUER = (
    "https://api.descope.com/v1/apps/agentic/"
    "P3Jl0aRvt7UXBxEaLnG2xqKvOJcm/"
    "RS3Jl17cYiS1eRcpqkDAvevdebaKG"
)
HOSTED_DISCOVERY_ENDPOINT = HOSTED_ISSUER + "/.well-known/openid-configuration"
HOSTED_AUTHORIZATION_ENDPOINT = HOSTED_ISSUER.replace(
    "/v1/apps/", "/oauth2/v1/apps/"
) + "/authorize"
HOSTED_TOKEN_ENDPOINT = HOSTED_ISSUER.replace(
    "/v1/apps/", "/oauth2/v1/apps/"
) + "/token"
OAUTH_TIMEOUT = 300
CALLBACK_CLIENT_TIMEOUT = 5
MAX_HOSTED_RESPONSE_BYTES = 1_000_000
ENROLLMENT_CHALLENGE_PREFIX = "Union Nexus setup challenge: "
ENROLLMENT_PROOF_LABEL = "Union Nexus setup proof"
ENROLLMENT_ASSERTION_PATTERN = r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"


class _LaunchLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "a" and attributes.get("id") == "launchapp":
            self.links.append(attributes.get("href") or "")


class LoginError(RuntimeError):
    """An error safe to display without exposing the browser response."""


class _NoNetworkRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise LoginError("Hosted Nexus setup returned an unexpected redirect")


def credential_path() -> Path:
    selected = os.environ.get("NEXUS_CREDENTIAL_FILE", "").strip()
    if selected:
        return Path(selected).expanduser()
    return Path.home() / ".config" / "nexus-mcp" / "credentials.json"


def decode_callback(callback: str, passport: str) -> str:
    """Validate Moodle's site/passport binding before accepting its token."""
    if len(callback) > 8192:
        raise LoginError("Nexus returned an invalid sign-in response")
    prefix = re.match(r"([A-Za-z][A-Za-z0-9+.-]{0,63})://token=", callback)
    if not prefix or prefix[1].lower() in BLOCKED_CALLBACK_SCHEMES:
        raise LoginError("Nexus returned an unsupported app callback")
    try:
        fields = base64.b64decode(callback[prefix.end():], validate=True).decode().split(":::")
    except (ValueError, UnicodeError):
        raise LoginError("Nexus returned an invalid sign-in response") from None
    expected = hashlib.md5((SITE + passport).encode()).hexdigest()  # Moodle's protocol, not password hashing.
    if len(fields) not in (2, 3) or not secrets.compare_digest(fields[0], expected):
        raise LoginError("Nexus sign-in response did not match this login attempt")
    token = fields[1]
    if not re.fullmatch(r"[A-Za-z0-9]{16,128}", token):
        raise LoginError("Nexus returned an invalid credential")
    return token  # Never retain the optional Moodle private token.


def save_credentials(token: str) -> None:
    path = credential_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            os.chmod(temporary, 0o600)
            json.dump({"site": SITE, "token": token}, output)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _is_launch_page(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc == "nexus.union.edu" and parts.path == LAUNCH_PATH


def _browser_token_in_context(context) -> str:  # noqa: ANN001
    from playwright.sync_api import Error

    passport = secrets.token_urlsafe(32)
    launch_url = SITE + LAUNCH_PATH + "?" + urlencode({
        "service": "moodle_mobile_app", "passport": passport, "urlscheme": "moodlemobile",
        "confirmed": "1",
    })
    callbacks: list[str] = []

    def response_received(response):
        # Only Moodle's own launch endpoint can supply a credential callback.
        if _is_launch_page(response.url):
            location = response.headers.get("location", "")
            if re.match(r"[A-Za-z][A-Za-z0-9+.-]{0,63}://token=", location):
                callbacks.append(location)
            elif "text/html" in response.headers.get("content-type", ""):
                # Moodle auto-clicks its native link on load. Capture the response
                # before that navigation can replace the page with a browser error.
                try:
                    html = response.text()
                except Error:
                    return
                if len(html) <= MAX_LAUNCH_HTML_CHARS:
                    parser = _LaunchLinks()
                    parser.feed(html)
                    if len(parser.links) == 1:
                        callbacks.append(parser.links[0])
                    elif parser.links:
                        callbacks.append("ambiguous-response")

    context.on("response", response_received)
    page = context.new_page()
    print("Sign in to Nexus in the browser window, including any Union MFA.", file=sys.stderr)
    try:
        page.goto(launch_url, wait_until="domcontentloaded", timeout=30_000)
    except Error:
        pass  # A custom-scheme redirect can report a navigation error after success.
    deadline = time.monotonic() + LOGIN_TIMEOUT
    while time.monotonic() < deadline:
        if callbacks:
            page.close()
            return decode_callback(callbacks[0], passport)
        if not context.pages:
            raise LoginError("Nexus sign-in window was closed")
        for candidate in context.pages:
            if _is_launch_page(candidate.url):
                try:
                    link = candidate.locator("a#launchapp").get_attribute(
                        "href", timeout=100
                    )
                    if link:
                        page.close()
                        return decode_callback(link, passport)
                except Error:
                    pass
        try:
            page.wait_for_timeout(200)
        except Error:
            raise LoginError("Nexus sign-in window was closed") from None
    raise LoginError(
        "Nexus sign-in timed out. This requires Nexus to enable Moodle mobile "
        "browser SSO and the mobile web service. No login settings were changed."
    )


def _launch_browser(playwright):  # noqa: ANN001
    from playwright.sync_api import Error

    for channel in ("chrome", "msedge", None):
        try:
            return playwright.chromium.launch(headless=False, channel=channel)
        except Error:
            continue
    raise LoginError(
        "Could not open a sign-in window. Use a desktop session and install "
        "Chrome, Edge, or run python -m playwright install chromium."
    )


def browser_token() -> str:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise LoginError(
            "Browser sign-in needs login dependencies. Install requirements-login.txt, "
            "then run python -m playwright install chromium."
        ) from None
    with sync_playwright() as playwright:
        browser = _launch_browser(playwright)
        try:
            context = browser.new_context()
            return _browser_token_in_context(context)
        finally:
            browser.close()


def _hosted_request(
    path: str,
    *,
    method: str = "GET",
    access_token: str | None = None,
    payload: dict | None = None,
) -> dict:
    body = json.dumps(payload).encode() if payload is not None else None
    request = Request(
        HOSTED_BASE_URL + path,
        data=body,
        method=method,
        headers={
            "Accept": "application/json",
            "Cache-Control": "no-store",
            "User-Agent": APP_USER_AGENT,
            **({"Authorization": f"Bearer {access_token}"} if access_token else {}),
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )
    try:
        with build_opener(_NoNetworkRedirects()).open(
            request, timeout=30
        ) as response:
            raw = response.read(MAX_HOSTED_RESPONSE_BYTES + 1)
    except HTTPError as error:
        try:
            messages = {
                401: "Hosted Nexus account authorization failed",
                403: "This account is not invited to the private Nexus connector",
                413: "Hosted Nexus rejected the connection request",
                503: "Hosted Nexus credential service is unavailable",
            }
            raise LoginError(
                messages.get(error.code, "Hosted Nexus rejected the request")
            ) from None
        finally:
            error.close()
    except (URLError, OSError):
        raise LoginError("Could not reach the hosted Nexus connector") from None
    if len(raw) > MAX_HOSTED_RESPONSE_BYTES:
        raise LoginError("Hosted Nexus returned an invalid response")
    try:
        result = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LoginError("Hosted Nexus returned an invalid response") from None
    if not isinstance(result, dict):
        raise LoginError("Hosted Nexus returned an invalid response")
    return result


def _oauth_access_token(
    config: dict | None = None, context=None, nexus_token_out: list[str] | None = None
) -> str:
    config = config or _hosted_request("/link/config")
    required = {
        "issuer", "authorization_endpoint", "token_endpoint", "client_id",
        "resource", "scope", "redirect_uri",
    }
    if (
        not required.issubset(config)
        or config["issuer"] != HOSTED_ISSUER
        or config["authorization_endpoint"] != HOSTED_AUTHORIZATION_ENDPOINT
        or config["token_endpoint"] != HOSTED_TOKEN_ENDPOINT
        or config["resource"] != HOSTED_SETUP_RESOURCE
        or config["scope"] != "nexus:link"
        or config["redirect_uri"] != "http://127.0.0.1/callback"
        or not isinstance(config["client_id"], str)
        or not config["client_id"]
        or config["client_id"].strip() != config["client_id"]
    ):
        raise LoginError("Hosted Nexus returned invalid OAuth configuration")
    preview_restricted = config.get("preview_restricted", False)
    if type(preview_restricted) is not bool:
        raise LoginError("Hosted Nexus returned invalid OAuth configuration")
    preview_setup_code = None
    if preview_restricted:
        preview_setup_code = os.environ.get("NEXUS_PREVIEW_SETUP_CODE", "")
        if not preview_setup_code or len(preview_setup_code) > 256:
            raise LoginError(
                "Set NEXUS_PREVIEW_SETUP_CODE to use this private preview"
            )

    discovery_request = Request(
        HOSTED_DISCOVERY_ENDPOINT,
        headers={
            "Accept": "application/json",
            "Cache-Control": "no-store",
            "User-Agent": APP_USER_AGENT,
        },
    )
    try:
        with build_opener(_NoNetworkRedirects()).open(
            discovery_request, timeout=30
        ) as response:
            discovery_raw = response.read(MAX_HOSTED_RESPONSE_BYTES + 1)
    except (HTTPError, URLError, OSError, LoginError):
        raise LoginError("Hosted Nexus could not verify OAuth configuration") from None
    if len(discovery_raw) > MAX_HOSTED_RESPONSE_BYTES:
        raise LoginError("Hosted Nexus returned invalid OAuth configuration")
    try:
        discovery = json.loads(discovery_raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LoginError("Hosted Nexus returned invalid OAuth configuration") from None
    if (
        not isinstance(discovery, dict)
        or discovery.get("issuer") != HOSTED_ISSUER
        or discovery.get("authorization_endpoint") != HOSTED_AUTHORIZATION_ENDPOINT
        or discovery.get("token_endpoint") != HOSTED_TOKEN_ENDPOINT
    ):
        raise LoginError("Hosted Nexus returned invalid OAuth configuration")
    issuer_parameter_required = (
        discovery.get("authorization_response_iss_parameter_supported") is True
    )

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    callback: dict[str, list[str]] = {}

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parts = urlsplit(self.path)
            if parts.path != "/callback":
                self.send_error(404)
                return
            candidate = parse_qs(parts.query)
            if candidate.get("state") != [state]:
                self.send_error(400)
                return
            callback.update(candidate)
            message = b"Union Nexus account authorization received. Return to the terminal."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(message)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(message)

        def log_message(self, _format, *_args):
            return

    class CallbackServer(http.server.HTTPServer):
        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(CALLBACK_CLIENT_TIMEOUT)
            return connection, address

    with CallbackServer(("127.0.0.1", 0), CallbackHandler) as server:
        server.timeout = 1
        redirect_uri = f"http://127.0.0.1:{server.server_port}/callback"
        authorize_url = config["authorization_endpoint"] + "?" + urlencode(
            {
                "response_type": "code",
                "client_id": config["client_id"],
                "redirect_uri": redirect_uri,
                "scope": config["scope"],
                "resource": config["resource"],
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        deadline = time.monotonic() + OAUTH_TIMEOUT

        def serve_callback() -> None:
            while not callback and time.monotonic() < deadline:
                try:
                    server.handle_request()
                except OSError:
                    return

        callback_thread = threading.Thread(target=serve_callback, daemon=True)
        callback_thread.start()
        print("Authorize your private hosted Nexus connection in the browser.", file=sys.stderr)
        if context is None:
            if not webbrowser.open(authorize_url):
                print(authorize_url, file=sys.stderr)
        else:
            from playwright.sync_api import Error

            page = context.new_page()
            try:
                page.goto(
                    authorize_url, wait_until="domcontentloaded", timeout=30_000
                )
            except Error:
                raise LoginError("Hosted Nexus did not start Union enrollment") from None
            challenge_text = None
            challenge_pattern = re.compile(
                re.escape(ENROLLMENT_CHALLENGE_PREFIX)
                + f"({ENROLLMENT_ASSERTION_PATTERN})"
            )
            challenge_locator = page.get_by_text(
                challenge_pattern, exact=False
            ).first
            while not callback and time.monotonic() < deadline:
                try:
                    challenge_text = challenge_locator.text_content(timeout=250)
                    if challenge_text:
                        break
                except Error:
                    continue
            if not callback:
                parts = urlsplit(page.url)
                trusted = urlsplit(config["authorization_endpoint"])
                if (
                    parts.scheme != trusted.scheme
                    or parts.netloc != trusted.netloc
                    or parts.username
                    or parts.password
                ):
                    raise LoginError("Hosted Nexus did not start Union enrollment")
                match = challenge_pattern.search(challenge_text or "")
                if match is None:
                    raise LoginError("Hosted Nexus returned an invalid enrollment request")
                nexus_token = _browser_token_in_context(context)
                enrollment = _hosted_request(
                    "/enroll/proof",
                    method="POST",
                    payload={
                        "challenge": match.group(1),
                        "token": nexus_token,
                        **(
                            {"preview_setup_code": preview_setup_code}
                            if preview_setup_code is not None
                            else {}
                        ),
                    },
                )
                proof = enrollment.get("proof")
                if not isinstance(proof, str) or not re.fullmatch(
                    ENROLLMENT_ASSERTION_PATTERN, proof
                ):
                    raise LoginError("Hosted Nexus returned an invalid enrollment proof")
                parts = urlsplit(page.url)
                if parts.scheme != trusted.scheme or parts.netloc != trusted.netloc:
                    raise LoginError("Hosted Nexus enrollment page changed unexpectedly")
                if nexus_token_out is not None:
                    nexus_token_out.append(nexus_token)
                try:
                    page.get_by_label(ENROLLMENT_PROOF_LABEL, exact=True).fill(proof)
                    page.get_by_role(
                        "button", name="Continue", exact=True
                    ).click(no_wait_after=True)
                except Error:
                    raise LoginError("Hosted Nexus could not submit Union enrollment") from None
        while not callback and time.monotonic() < deadline:
            time.sleep(0.05)
        callback_thread.join(timeout=2)
    if not callback:
        raise LoginError("Hosted Nexus account authorization timed out")
    callback_issuer = callback.get("iss")
    if callback_issuer is not None and callback_issuer != [HOSTED_ISSUER]:
        raise LoginError("Hosted Nexus account authorization did not match this attempt")
    if issuer_parameter_required and callback_issuer != [HOSTED_ISSUER]:
        raise LoginError("Hosted Nexus account authorization did not match this attempt")
    if (
        "error" in callback
        or len(callback.get("code", [])) != 1
        or not callback["code"][0].strip()
    ):
        raise LoginError("Hosted Nexus account authorization was denied")

    token_request = Request(
        config["token_endpoint"],
        data=urlencode(
            {
                "grant_type": "authorization_code",
                "code": callback["code"][0],
                "client_id": config["client_id"],
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
                "resource": config["resource"],
            }
        ).encode(),
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "Cache-Control": "no-store",
            "User-Agent": APP_USER_AGENT,
        },
    )
    try:
        with build_opener(_NoNetworkRedirects()).open(
            token_request, timeout=30
        ) as response:
            raw = response.read(MAX_HOSTED_RESPONSE_BYTES + 1)
    except (HTTPError, URLError, OSError, LoginError):
        raise LoginError("Hosted Nexus could not finish account authorization") from None
    if len(raw) > MAX_HOSTED_RESPONSE_BYTES:
        raise LoginError("Hosted Nexus returned an invalid token response")
    try:
        token_response = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LoginError("Hosted Nexus returned an invalid token response") from None
    access_token = token_response.get("access_token") if isinstance(token_response, dict) else None
    if not isinstance(access_token, str) or not access_token:
        raise LoginError("Hosted Nexus returned an invalid token response")
    return access_token


def _confirm_link() -> None:
    if not sys.stdin.isatty():
        raise LoginError("Run nexus-mcp link in an interactive terminal to confirm consent")
    print(
        "This will sign in to Union Nexus and transfer the resulting Moodle "
        "mobile-service credential directly to your private hosted connector. "
        "The connector uses it only through its 11 read-only MCP tools. Your "
        "password and MFA stay in the official Union sign-in window. The credential "
        "will not be saved on this computer.",
        file=sys.stderr,
    )
    if input("Type LINK to continue: ").strip() != "LINK":
        raise LoginError("Nexus account link cancelled")


def _browser_handoff_url(config: dict, token: object) -> str:
    configured_url = config.get("browser_handoff_url")
    if (
        configured_url != HOSTED_BASE_URL + "/browser/continue"
        or not isinstance(token, str)
        or not re.fullmatch(r"[A-Za-z0-9._~-]{32,512}", token)
    ):
        raise LoginError("Hosted Nexus returned an invalid browser handoff")
    return configured_url + "#" + urlencode({"t": token})


def _macos_sensitive_browser_opener():  # noqa: ANN201
    if sys.platform != "darwin":
        raise LoginError("Regular-browser handoff currently requires macOS")
    try:
        import ctypes

        core_foundation = ctypes.CDLL(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        launch_services = ctypes.CDLL(
            "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
            "LaunchServices.framework/LaunchServices"
        )
        core_foundation.CFURLCreateWithBytes.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.c_long,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        core_foundation.CFURLCreateWithBytes.restype = ctypes.c_void_p
        core_foundation.CFRelease.argtypes = [ctypes.c_void_p]
        launch_services.LSOpenCFURLRef.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        launch_services.LSOpenCFURLRef.restype = ctypes.c_int32
    except (AttributeError, OSError):
        raise LoginError("Secure regular-browser handoff is unavailable") from None

    def open_url(url: str) -> None:
        encoded = url.encode("utf-8")
        if len(encoded) > 8192:
            raise LoginError("Hosted Nexus returned an invalid browser handoff")
        buffer = (ctypes.c_uint8 * len(encoded)).from_buffer_copy(encoded)
        url_ref = core_foundation.CFURLCreateWithBytes(
            None, buffer, len(encoded), 0x08000100, None
        )
        if not url_ref:
            raise LoginError("Secure regular-browser handoff is unavailable")
        try:
            status = launch_services.LSOpenCFURLRef(url_ref, None)
        finally:
            core_foundation.CFRelease(url_ref)
        if status != 0:
            raise LoginError("Secure regular-browser handoff is unavailable")

    return open_url


def link() -> None:
    config = _hosted_request("/link/config")
    if config.get("self_service") is True:
        return _self_service_link(config)
    access_token = _oauth_access_token(config)
    status = _hosted_request("/link", access_token=access_token)
    if status.get("eligible") is not True:
        raise LoginError("This account is not invited to the private Nexus connector")
    _confirm_link()
    nexus_token = browser_token()
    try:
        validate_nexus_token(nexus_token)
        result = _hosted_request(
            "/link",
            method="PUT",
            access_token=access_token,
            payload={"token": nexus_token},
        )
    except NexusCredentialError as error:
        raise LoginError(str(error)) from None
    if result.get("linked") is not True:
        raise LoginError("Hosted Nexus did not confirm the account link")
    print("Nexus is linked to your hosted account.", file=sys.stderr)


def _self_service_link(config: dict) -> None:
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise LoginError("Hosted setup requires the browser dependencies") from None
    open_sensitive_url = None
    if config.get("browser_handoff_url") is not None:
        _browser_handoff_url(config, "x" * 32)
        open_sensitive_url = _macos_sensitive_browser_opener()
    _confirm_link()
    with sync_playwright() as playwright:
        browser = _launch_browser(playwright)
        try:
            context = browser.new_context()
            nexus_tokens: list[str] = []
            access_token = _oauth_access_token(config, context, nexus_tokens)
            if len(nexus_tokens) != 1:
                raise LoginError("Hosted Nexus did not finish Union enrollment")
            result = _hosted_request(
                "/link",
                method="PUT",
                access_token=access_token,
                payload={"token": nexus_tokens[0]},
            )
            if result.get("linked") is not True:
                raise LoginError("Hosted Nexus did not confirm the account link")
            if open_sensitive_url is not None:
                handoff = _hosted_request(
                    "/link/handoff", method="POST", access_token=access_token
                )
                ordinary_browser_url = _browser_handoff_url(
                    config, handoff.get("token")
                )
                open_sensitive_url(ordinary_browser_url)
                print(
                    "Nexus is linked. Finish connector approval in your regular browser.",
                    file=sys.stderr,
                )
                print(f"Use {HOSTED_BASE_URL}/mcp as the ChatGPT MCP server URL.", file=sys.stderr)
                return
            else:
                print(
                    "Nexus is linked. Finish ChatGPT and Claude in the open browser.",
                    file=sys.stderr,
                )
                for url in ("https://chatgpt.com/plugins", "https://claude.ai/"):
                    try:
                        context.new_page().goto(url)
                    except Error:
                        print(f"Open {url} to finish connector approval.", file=sys.stderr)
            if sys.stdin.isatty():
                input("Press Enter after both connector approvals are finished: ")
        except Error:
            raise LoginError("Hosted Nexus browser setup failed") from None
        finally:
            try:
                browser.close()
            except Error:
                pass


def unlink() -> None:
    config = _hosted_request("/link/config")
    if config.get("self_service") is True:
        return _self_service_unlink(config)
    access_token = _oauth_access_token(config)
    result = _hosted_request("/link", method="DELETE", access_token=access_token)
    if result.get("linked") is not False:
        raise LoginError("Hosted Nexus did not confirm the disconnect")
    print("Nexus is disconnected from your hosted account.", file=sys.stderr)


def _self_service_unlink(config: dict) -> None:
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise LoginError("Hosted setup requires the browser dependencies") from None
    with sync_playwright() as playwright:
        browser = _launch_browser(playwright)
        try:
            context = browser.new_context()
            access_token = _oauth_access_token(config, context, [])
            result = _hosted_request(
                "/link", method="DELETE", access_token=access_token
            )
            if result.get("linked") is not False:
                raise LoginError("Hosted Nexus did not confirm the disconnect")
        except Error:
            raise LoginError("Hosted Nexus browser setup failed") from None
        finally:
            try:
                browser.close()
            except Error:
                pass
    print("Nexus is disconnected from your hosted account.", file=sys.stderr)


def login() -> None:
    from server import _shared_mode

    if _shared_mode():
        raise LoginError("Desktop sign-in is unavailable in shared server mode")

    token = browser_token()
    try:
        validate_nexus_token(token)
    except NexusCredentialError as error:
        raise LoginError(str(error)) from None
    save_credentials(token)
    print("Connected to Nexus. You can close the sign-in window.", file=sys.stderr)


if __name__ == "__main__":
    try:
        command = sys.argv[1] if len(sys.argv) == 2 else "login"
        if command == "login":
            login()
        elif command == "link":
            link()
        elif command == "unlink":
            unlink()
        else:
            raise LoginError("Usage: nexus_login.py [login|link|unlink]")
    except (LoginError, OSError) as error:
        # OSError can include file paths; never dump a browser or network exception.
        print(str(error) if isinstance(error, LoginError) else "Could not save Nexus sign-in", file=sys.stderr)
        raise SystemExit(1) from None
