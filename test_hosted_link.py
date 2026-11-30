import json
import io
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

import nexus_login
from nexus_auth import APP_USER_AGENT


CONFIG = {
    "issuer": nexus_login.HOSTED_ISSUER,
    "authorization_endpoint": nexus_login.HOSTED_ISSUER.replace(
        "/v1/apps/", "/oauth2/v1/apps/"
    ) + "/authorize",
    "token_endpoint": nexus_login.HOSTED_ISSUER.replace(
        "/v1/apps/", "/oauth2/v1/apps/"
    ) + "/token",
    "client_id": "native-link-client",
    "resource": nexus_login.HOSTED_BASE_URL + "/mcp",
    "scope": "nexus:link",
    "redirect_uri": "http://127.0.0.1/callback",
}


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
    def __init__(self, discovery):
        self.discovery = discovery
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        if request.full_url == nexus_login.HOSTED_DISCOVERY_ENDPOINT:
            return Response(json.dumps(self.discovery).encode())
        return Response(json.dumps({"access_token": "hosted-access"}).encode())


class HostedLinkTest(unittest.TestCase):
    def oauth(
        self,
        *,
        callback_issuer=nexus_login.HOSTED_ISSUER,
        issuer_parameter_supported=None,
        send_stale_state=False,
    ):
        discovery = {
            "issuer": nexus_login.HOSTED_ISSUER,
            "authorization_endpoint": nexus_login.HOSTED_AUTHORIZATION_ENDPOINT,
            "token_endpoint": nexus_login.HOSTED_TOKEN_ENDPOINT,
        }
        if issuer_parameter_supported is not None:
            discovery["authorization_response_iss_parameter_supported"] = (
                issuer_parameter_supported
            )
        opener = Opener(discovery)

        def open_browser(url):
            query = parse_qs(urlsplit(url).query)
            callback_fields = {
                "code": "one-time-code",
                "state": query["state"][0],
            }
            if callback_issuer is not None:
                callback_fields["iss"] = callback_issuer

            def callbacks():
                if send_stale_state:
                    stale = query["redirect_uri"][0] + "?" + urlencode(
                        {"code": "stale-code", "state": "stale-state"}
                    )
                    try:
                        urlopen(stale).read()
                    except HTTPError as error:
                        error.close()
                callback = query["redirect_uri"][0] + "?" + urlencode(
                    callback_fields
                )
                urlopen(callback).read()

            threading.Thread(target=callbacks, daemon=True).start()
            return True

        with (
            patch.object(nexus_login, "_hosted_request", return_value=CONFIG),
            patch.object(nexus_login.webbrowser, "open", side_effect=open_browser),
            patch.object(nexus_login, "build_opener", return_value=opener),
        ):
            token = nexus_login._oauth_access_token()
        self.assertEqual(
            opener.requests[0].full_url, nexus_login.HOSTED_DISCOVERY_ENDPOINT
        )
        self.assertEqual(opener.requests[0].headers["User-agent"], APP_USER_AGENT)
        token_request = opener.requests[-1]
        self.assertEqual(token_request.full_url, nexus_login.HOSTED_TOKEN_ENDPOINT)
        self.assertEqual(token_request.headers["User-agent"], APP_USER_AGENT)
        body = parse_qs(token_request.data.decode())
        self.assertEqual(body["resource"], [CONFIG["resource"]])
        self.assertEqual(body["client_id"], [CONFIG["client_id"]])
        self.assertEqual(body["grant_type"], ["authorization_code"])
        self.assertIn("code_verifier", body)
        return token

    def test_pkce_loopback_accepts_missing_issuer_when_not_advertised(self):
        self.assertEqual(self.oauth(callback_issuer=None), "hosted-access")

    def test_pkce_loopback_validates_issuer_when_present(self):
        self.assertEqual(self.oauth(), "hosted-access")
        with self.assertRaisesRegex(nexus_login.LoginError, "did not match"):
            self.oauth(callback_issuer="https://example.com")

    def test_pkce_loopback_requires_issuer_when_discovery_advertises_it(self):
        with self.assertRaisesRegex(nexus_login.LoginError, "did not match"):
            self.oauth(callback_issuer=None, issuer_parameter_supported=True)
        with self.assertRaisesRegex(nexus_login.LoginError, "did not match"):
            self.oauth(
                callback_issuer="https://example.com",
                issuer_parameter_supported=True,
            )

    def test_stale_state_does_not_consume_callback_attempt(self):
        self.assertEqual(self.oauth(send_stale_state=True), "hosted-access")

    def test_self_service_uses_provider_challenge_without_exposing_token_to_provider(self):
        discovery = {
            "issuer": nexus_login.HOSTED_ISSUER,
            "authorization_endpoint": nexus_login.HOSTED_AUTHORIZATION_ENDPOINT,
            "token_endpoint": nexus_login.HOSTED_TOKEN_ENDPOINT,
        }
        opener = Opener(discovery)
        observed = {}

        class Page:
            url = nexus_login.HOSTED_AUTHORIZATION_ENDPOINT

            def goto(self, url, **_kwargs):
                if url.startswith(nexus_login.HOSTED_AUTHORIZATION_ENDPOINT):
                    observed["authorize"] = parse_qs(urlsplit(url).query)
                    return

            def get_by_text(self, pattern, exact):
                observed["challenge_pattern"] = (pattern, exact)
                return SimpleNamespace(
                    first=SimpleNamespace(
                        text_content=lambda timeout: (
                            nexus_login.ENROLLMENT_CHALLENGE_PREFIX
                            + "challenge.payload"
                        )
                    )
                )

            def get_by_label(self, label, exact):
                self.label = (label, exact)
                return SimpleNamespace(fill=lambda value: observed.update(proof=value))

            def get_by_role(self, role, name, exact):
                observed["submit"] = (role, name, exact)

                def click(**_kwargs):
                    fields = {
                    "code": "one-time-code",
                    "state": observed["authorize"]["state"][0],
                    "iss": nexus_login.HOSTED_ISSUER,
                    }
                    callback = observed["authorize"]["redirect_uri"][0]
                    threading.Thread(
                        target=lambda: urlopen(
                            callback + "?" + urlencode(fields)
                        ).read(),
                        daemon=True,
                    ).start()

                return SimpleNamespace(click=click)

        page = Page()

        context = SimpleNamespace(new_page=lambda: page)
        config = {
            **CONFIG,
            "self_service": True,
            "preview_restricted": True,
        }
        tokens = []

        def hosted_request(path, **kwargs):
            observed["proof_request"] = (path, kwargs)
            return {"proof": "proof.payload"}

        with (
            patch.dict(
                nexus_login.os.environ,
                {"NEXUS_PREVIEW_SETUP_CODE": "preview-code"},
            ),
            patch.object(nexus_login, "build_opener", return_value=opener),
            patch.object(nexus_login, "_hosted_request", side_effect=hosted_request),
            patch.object(
                nexus_login, "_browser_token_in_context", return_value="a" * 32
            ),
        ):
            access = nexus_login._oauth_access_token(config, context, tokens)
        self.assertEqual(access, "hosted-access")
        self.assertEqual(tokens, ["a" * 32])
        self.assertEqual(observed["proof_request"][0], "/enroll/proof")
        self.assertEqual(
            observed["proof_request"][1]["payload"],
            {
                "challenge": "challenge.payload",
                "token": "a" * 32,
                "preview_setup_code": "preview-code",
            },
        )
        self.assertEqual(observed["proof"], "proof.payload")
        self.assertEqual(page.label, (nexus_login.ENROLLMENT_PROOF_LABEL, True))

    def test_preview_code_is_required_before_oauth_or_union_sign_in(self):
        config = {**CONFIG, "self_service": True, "preview_restricted": True}
        with (
            patch.dict(nexus_login.os.environ, {}, clear=True),
            patch.object(nexus_login, "build_opener") as opener,
        ):
            with self.assertRaisesRegex(
                nexus_login.LoginError, "NEXUS_PREVIEW_SETUP_CODE"
            ):
                nexus_login._oauth_access_token(config, object(), [])
        opener.assert_not_called()

    def test_link_preflights_invite_before_opening_union_login(self):
        with (
            patch.object(nexus_login, "_oauth_access_token", return_value="access"),
            patch.object(
                nexus_login,
                "_hosted_request",
                return_value={"eligible": False, "linked": False},
            ),
            patch.object(nexus_login, "browser_token") as browser_token,
        ):
            with self.assertRaisesRegex(nexus_login.LoginError, "not invited"):
                nexus_login.link()
        browser_token.assert_not_called()

    def test_link_validates_without_saving_and_uploads_only_after_preflight(self):
        calls = []

        def request(path, **kwargs):
            calls.append((path, kwargs))
            if kwargs.get("method") == "PUT":
                return {"linked": True}
            return {"eligible": True}

        with (
            patch.object(nexus_login, "_oauth_access_token", return_value="access"),
            patch.object(nexus_login, "_hosted_request", side_effect=request),
            patch.object(nexus_login, "browser_token", return_value="a" * 32),
            patch.object(nexus_login, "_confirm_link"),
            patch.object(nexus_login, "validate_nexus_token") as validate,
            patch.object(nexus_login, "save_credentials") as save,
        ):
            nexus_login.link()
        validate.assert_called_once_with("a" * 32)
        save.assert_not_called()
        self.assertEqual(calls[0], ("/link/config", {}))
        self.assertEqual(calls[1], ("/link", {"access_token": "access"}))
        self.assertEqual(
            calls[2],
            (
                "/link",
                {
                    "method": "PUT",
                    "access_token": "access",
                    "payload": {"token": "a" * 32},
                },
            ),
        )

    def test_unlink_never_requests_a_nexus_credential(self):
        with (
            patch.object(nexus_login, "_oauth_access_token", return_value="access"),
            patch.object(
                nexus_login,
                "_hosted_request",
                return_value={"linked": False},
            ) as request,
            patch.object(nexus_login, "browser_token") as browser_token,
        ):
            nexus_login.unlink()
        browser_token.assert_not_called()
        self.assertEqual(
            request.call_args_list,
            [
                unittest.mock.call("/link/config"),
                unittest.mock.call(
                    "/link", method="DELETE", access_token="access"
                ),
            ],
        )

    def test_link_requires_explicit_interactive_consent(self):
        with patch.object(nexus_login.sys.stdin, "isatty", return_value=False):
            with self.assertRaisesRegex(nexus_login.LoginError, "interactive terminal"):
                nexus_login._confirm_link()
        with (
            patch.object(nexus_login.sys.stdin, "isatty", return_value=True),
            patch("builtins.input", return_value="no"),
        ):
            with self.assertRaisesRegex(nexus_login.LoginError, "cancelled"):
                nexus_login._confirm_link()
        disclosure = io.StringIO()
        with (
            patch.object(nexus_login.sys.stdin, "isatty", return_value=True),
            patch("builtins.input", return_value="LINK"),
            patch.object(nexus_login.sys, "stderr", disclosure),
        ):
            nexus_login._confirm_link()
        self.assertIn("Moodle mobile-service credential", disclosure.getvalue())
        self.assertIn("11 read-only MCP tools", disclosure.getvalue())
        self.assertNotIn("read-only Nexus credential", disclosure.getvalue())

    def test_self_service_keeps_one_browser_context_for_both_platforms(self):
        opened = []

        class Page:
            def goto(self, url):
                opened.append(url)

        class Context:
            def new_page(self):
                return Page()

        context = Context()
        browser = SimpleNamespace(
            new_context=lambda: context,
            close=lambda: opened.append("closed"),
        )

        class Manager:
            def __enter__(self):
                return SimpleNamespace()

            def __exit__(self, *_args):
                return None

        def authorize(_config, received_context, tokens):
            self.assertIs(received_context, context)
            tokens.append("a" * 32)
            return "access"

        with (
            patch("playwright.sync_api.sync_playwright", return_value=Manager()),
            patch.object(nexus_login, "_launch_browser", return_value=browser),
            patch.object(nexus_login, "_confirm_link"),
            patch.object(nexus_login, "_oauth_access_token", side_effect=authorize),
            patch.object(
                nexus_login, "_hosted_request", return_value={"linked": True}
            ) as request,
            patch.object(nexus_login.sys.stdin, "isatty", return_value=True),
            patch("builtins.input", return_value=""),
        ):
            nexus_login._self_service_link({"self_service": True})

        request.assert_called_once_with(
            "/link",
            method="PUT",
            access_token="access",
            payload={"token": "a" * 32},
        )
        self.assertEqual(
            opened,
            ["https://chatgpt.com/plugins", "https://claude.ai/", "closed"],
        )

    def test_self_service_hands_off_to_pinned_regular_browser(self):
        context = object()
        browser = SimpleNamespace(
            new_context=lambda: context,
            close=lambda: None,
        )

        class Manager:
            def __enter__(self):
                return SimpleNamespace()

            def __exit__(self, *_args):
                return None

        def authorize(_config, received_context, tokens):
            self.assertIs(received_context, context)
            tokens.append("a" * 32)
            return "access"

        calls = []

        def request(path, **kwargs):
            calls.append((path, kwargs))
            if path == "/link/handoff":
                return {"token": "h" * 48}
            return {"linked": True}

        config = {
            "self_service": True,
            "browser_handoff_url": nexus_login.HOSTED_BASE_URL + "/browser/continue",
        }
        sensitive_urls = []
        with (
            patch("playwright.sync_api.sync_playwright", return_value=Manager()),
            patch.object(nexus_login, "_launch_browser", return_value=browser),
            patch.object(nexus_login, "_confirm_link"),
            patch.object(nexus_login, "_oauth_access_token", side_effect=authorize),
            patch.object(nexus_login, "_hosted_request", side_effect=request),
            patch.object(
                nexus_login,
                "_macos_sensitive_browser_opener",
                return_value=sensitive_urls.append,
            ),
            patch.object(nexus_login.webbrowser, "open") as subprocess_browser,
            patch.object(nexus_login.sys.stdin, "isatty", return_value=False),
        ):
            nexus_login._self_service_link(config)

        self.assertEqual(
            calls,
            [
                (
                    "/link",
                    {
                        "method": "PUT",
                        "access_token": "access",
                        "payload": {"token": "a" * 32},
                    },
                ),
                (
                    "/link/handoff",
                    {"method": "POST", "access_token": "access"},
                ),
            ],
        )
        subprocess_browser.assert_not_called()
        self.assertEqual(len(sensitive_urls), 1)
        opened_url = sensitive_urls[0]
        self.assertEqual(urlsplit(opened_url).netloc, urlsplit(nexus_login.HOSTED_BASE_URL).netloc)
        self.assertFalse(urlsplit(opened_url).query)
        self.assertEqual(
            parse_qs(urlsplit(opened_url).fragment),
            {"t": ["h" * 48]},
        )

    def test_sensitive_browser_handoff_fails_closed_off_macos(self):
        with (
            patch.object(nexus_login.sys, "platform", "linux"),
            self.assertRaisesRegex(nexus_login.LoginError, "requires macOS"),
        ):
            nexus_login._macos_sensitive_browser_opener()

    def test_browser_handoff_rejects_unpinned_provider_urls(self):
        base = {
            "browser_handoff_url": nexus_login.HOSTED_BASE_URL + "/browser/continue"
        }
        self.assertIn("t=", nexus_login._browser_handoff_url(base, "h" * 48))
        for url in (
            "https://evil.example/browser/continue",
            nexus_login.HOSTED_BASE_URL.replace("https:", "http:") + "/browser/continue",
            nexus_login.HOSTED_BASE_URL + "/browser/consent",
            nexus_login.HOSTED_BASE_URL + "/browser/continue?next=https://evil.example",
            nexus_login.HOSTED_BASE_URL + "/browser/continue#t=untrusted",
        ):
            with self.subTest(url=url), self.assertRaisesRegex(
                nexus_login.LoginError, "invalid browser handoff"
            ):
                nexus_login._browser_handoff_url(
                    {"browser_handoff_url": url}, "h" * 48
                )

    def test_self_service_unlink_uses_verified_setup_browser(self):
        closed = []
        context = object()
        browser = SimpleNamespace(
            new_context=lambda: context,
            close=lambda: closed.append(True),
        )

        class Manager:
            def __enter__(self):
                return SimpleNamespace()

            def __exit__(self, *_args):
                return None

        def authorize(_config, received_context, _tokens):
            self.assertIs(received_context, context)
            return "access"

        with (
            patch("playwright.sync_api.sync_playwright", return_value=Manager()),
            patch.object(nexus_login, "_launch_browser", return_value=browser),
            patch.object(nexus_login, "_oauth_access_token", side_effect=authorize),
            patch.object(
                nexus_login, "_hosted_request", return_value={"linked": False}
            ) as request,
        ):
            nexus_login._self_service_unlink({"self_service": True})
        request.assert_called_once_with(
            "/link", method="DELETE", access_token="access"
        )
        self.assertEqual(closed, [True])
