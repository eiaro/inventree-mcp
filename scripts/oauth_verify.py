"""Operational verification of the deployed remote MCP endpoint with real OAuth tokens.

Obtains access tokens through the **Authorization Code flow with PKCE (S256)** in the
operator's browser, so Keycloak's login, including MFA, is used unchanged. No Direct Access
Grants, no client credentials grant. Tokens and secrets are kept in memory only, never
printed, logged or written to disk.

Usage (from the repository root, on a workstation with a browser):

    uv run python scripts/oauth_verify.py --mcp-url https://mcp.example.com/mcp \\
        --issuer https://auth.example.com/realms/example
    # add --write-mode when the server runs with write mode enabled, and for example:
    uv run python scripts/oauth_verify.py --mcp-url URL --issuer ISSUER --second-user \\
        --audience-only-scope audience-only --pause-for-restart --wait-for-expiry

It needs a pre-registered **public** client (default ``inventree-mcp-verify``) with:
standard flow only, PKCE S256, redirect ``http://127.0.0.1:53682/callback``, and the client
scope ``inventree:read`` as an **Optional** scope (docs/remote-access.md).

Checks: protected-resource metadata (a public /healthz is informational only); anonymous
and garbage tokens (401); GET and DELETE on /mcp (405); initialize, tools/list (50 read-only
tools, or 58 with ``--write-mode``) and the get_server_info description
and result with a valid token; foreign Origin (403); a token without ``inventree:read``
(401/403); optional audience-only scope (403); optional second, non-allowlisted user (401);
refresh-token grant; optional restart pause (E4); optional expiry wait (B6).

Exit status: 0 all checks passed; 1 a check failed; 3 usage or OAuth setup error.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Final, cast

import httpx2

EXPECTED_READ_TOOLS: Final = 50
EXPECTED_WRITE_MODE_TOOLS: Final = 58
PROTOCOL: Final = "2025-11-25"
HEADERS: Final = {
    "content-type": "application/json",
    "accept": "application/json, text/event-stream",
}
INIT: Final = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": PROTOCOL,
        "capabilities": {},
        "clientInfo": {"name": "inventree-mcp-oauth-verify", "version": "0"},
    },
}
LIST: Final = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
INFO: Final = {
    "jsonrpc": "2.0",
    "id": 3,
    "method": "tools/call",
    "params": {"name": "get_server_info", "arguments": {}},
}


class SetupError(Exception):
    """A usage or OAuth problem. The message never contains a token or secret."""


# ------------------------------------------------------------------ PKCE and callback


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.decode().rstrip("=")


def check_callback(query: dict[str, list[str]], *, state: str, issuer: str) -> str:
    """Validate the authorization response (state, RFC 9207 iss, error) and return the code."""
    if query.get("state") != [state]:
        raise SetupError("authorization response has a wrong or missing state")
    if "iss" in query and query["iss"] != [issuer]:
        raise SetupError("authorization response comes from a different issuer")
    if "error" in query:
        raise SetupError(f"authorization failed: {query['error'][0][:80]}")
    codes = query.get("code")
    if not codes or not codes[0]:
        raise SetupError("authorization response has no code")
    return codes[0]


class _Callback(BaseHTTPRequestHandler):
    result: dict[str, list[str]] | None = None
    done = threading.Event()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != "/callback":
            self.send_response(404)
            self.end_headers()
            return
        type(self).result = urllib.parse.parse_qs(parsed.query)
        body = b"Login received. You can close this window and return to the terminal."
        self.send_response(200)
        self.send_header("content-type", "text/plain; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        type(self).done.set()

    def log_message(self, format: str, *args: object) -> None:
        return  # the query string holds the authorization code


@dataclass
class Tokens:
    access: str
    refresh: str | None
    expires_at: float


@dataclass
class OAuth:
    issuer: str
    client_id: str
    port: int
    resource: str
    client_secret: str | None = None
    timeout: float = 300.0
    _metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.port}/callback"

    def discover(self, http: httpx2.Client) -> None:
        response = http.get(f"{self.issuer}/.well-known/openid-configuration")
        if response.status_code != 200:
            raise SetupError(f"discovery failed: HTTP {response.status_code}")
        metadata = response.json()
        if metadata.get("issuer") != self.issuer:
            raise SetupError("discovery issuer does not match")
        if "S256" not in metadata.get("code_challenge_methods_supported", []):
            raise SetupError("the authorization server does not advertise PKCE S256")
        self._metadata = metadata

    def login(self, http: httpx2.Client, *, scope: str, force_login: bool = False) -> Tokens:
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(24)
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": self.resource,  # RFC 8707, as MCP clients send it
        }
        if force_login:
            params["prompt"] = "login"
        url = f"{self._metadata['authorization_endpoint']}?{urllib.parse.urlencode(params)}"
        _Callback.result = None
        _Callback.done.clear()
        server = HTTPServer(("127.0.0.1", self.port), _Callback)
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        print(f"  browser: log in{' (as the OTHER user)' if force_login else ''} …")
        if not webbrowser.open(url):
            print(f"  open this URL manually: {url}")
        finished = _Callback.done.wait(self.timeout)
        server.server_close()
        # Set by the handler thread; read through cast so mypy does not keep the earlier None.
        result = cast("dict[str, list[str]] | None", _Callback.result)
        if not finished or result is None:
            raise SetupError("no authorization response received in time")
        code = check_callback(result, state=state, issuer=self.issuer)
        return self._token(
            http,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
                "code_verifier": verifier,
                "resource": self.resource,
            },
        )

    def refresh(self, http: httpx2.Client, tokens: Tokens) -> Tokens:
        if tokens.refresh is None:
            raise SetupError("no refresh token was issued")
        return self._token(http, {"grant_type": "refresh_token", "refresh_token": tokens.refresh})

    def _token(self, http: httpx2.Client, form: dict[str, str]) -> Tokens:
        if self.client_secret is None:
            response = http.post(
                self._metadata["token_endpoint"], data={**form, "client_id": self.client_id}
            )
        else:
            response = http.post(
                self._metadata["token_endpoint"],
                data=form,
                auth=httpx2.BasicAuth(self.client_id, self.client_secret),
            )
        if response.status_code != 200:
            error = response.json().get("error", "unknown") if response.content else "unknown"
            raise SetupError(f"token request failed: HTTP {response.status_code} {error}")
        body = response.json()
        return Tokens(
            access=body["access_token"],
            refresh=body.get("refresh_token"),
            expires_at=time.time() + float(body.get("expires_in", 60)),
        )


# ------------------------------------------------------------------ checks


def claims(token: str) -> dict[str, Any]:
    """Unverified payload, for reporting booleans only (the server does the verification)."""
    try:
        part = token.split(".")[1]
        return dict(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))))
    except (IndexError, ValueError):
        return {}


@dataclass
class Report:
    results: list[tuple[str, bool, str]] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str) -> None:
        self.results.append((name, ok, detail))
        print(f"  {'PASS' if ok else 'FAIL'}  {name}: {detail}")

    @property
    def passed(self) -> bool:
        return bool(self.results) and all(ok for _, ok, _ in self.results)


def post(
    http: httpx2.Client, url: str, body: dict[str, Any], token: str | None, **extra: str
) -> httpx2.Response:
    headers = {**HEADERS, **extra}
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    return http.post(url, json=body, headers=headers)


def run(args: argparse.Namespace, http: httpx2.Client, oauth: OAuth, report: Report) -> None:
    mcp = args.mcp_url
    base = mcp.rsplit("/", 1)[0]
    path = urllib.parse.urlsplit(mcp).path

    print("Endpoints")
    # /healthz is for the container health check on the internal network; it need not be
    # published through the reverse proxy, so its public status is informational only.
    health = http.get(f"{base}/healthz")
    print(f"  INFO  A2 public /healthz: HTTP {health.status_code} (not required publicly)")
    prm = http.get(f"{base}/.well-known/oauth-protected-resource{path}")
    meta = prm.json() if prm.status_code == 200 else {}
    report.check(
        "A3 resource metadata",
        meta.get("resource") == mcp
        and [s.rstrip("/") for s in meta.get("authorization_servers", [])] == [args.issuer]
        and args.scope in meta.get("scopes_supported", []),
        f"HTTP {prm.status_code}",
    )
    anon = post(http, mcp, INIT, None)
    report.check(
        "B1 anonymous",
        anon.status_code == 401
        and "resource_metadata=" in anon.headers.get("www-authenticate", ""),
        f"HTTP {anon.status_code}",
    )
    garbage = post(http, mcp, INIT, "x.y.z")
    report.check("B2 garbage token", garbage.status_code == 401, f"HTTP {garbage.status_code}")
    for method in ("GET", "DELETE"):
        r = http.request(method, mcp, headers={"accept": "text/event-stream"})
        report.check(f"R2 {method} /mcp", r.status_code == 405, f"HTTP {r.status_code}")

    print("Valid token (allowlisted user)")
    good = oauth.login(http, scope=f"openid {args.scope}")
    c = claims(good.access)
    raw_aud = c.get("aud")
    aud: list[Any] = raw_aud if isinstance(raw_aud, list) else [raw_aud]
    has_scope = args.scope in str(c.get("scope", "")).split()
    print(f"  token: aud has MCP URL={mcp in aud}, scope has {args.scope}={has_scope}")
    init = post(http, mcp, INIT, good.access)
    report.check("C1 initialize", init.status_code == 200, f"HTTP {init.status_code}")
    listing = post(http, mcp, LIST, good.access)
    tools = listing.json().get("result", {}).get("tools", []) if listing.status_code == 200 else []
    expected = EXPECTED_WRITE_MODE_TOOLS if args.write_mode else EXPECTED_READ_TOOLS
    report.check(
        "C1 tools/list", len(tools) == expected, f"{len(tools)} tools (expected {expected})"
    )
    description = next(
        (t.get("description", "") for t in tools if t.get("name") == "get_server_info"), ""
    )
    report.check(
        "R1 get_server_info description",
        "not available yet" not in description and "stock items" in description,
        "current" if "not available yet" not in description else "stale",
    )
    info = post(http, mcp, INFO, good.access)
    structured = (
        info.json().get("result", {}).get("structuredContent", {})
        if info.status_code == 200
        else {}
    )
    report.check(
        "C3 get_server_info",
        structured.get("ordinary_operations_allowed") is True,
        f"compatibility={structured.get('compatibility_status')}",
    )
    origin = post(http, mcp, INIT, good.access, origin="https://evil.example")
    report.check("B7 foreign Origin", origin.status_code == 403, f"HTTP {origin.status_code}")

    print("Token without the required scope (and its audience)")
    weak = oauth.login(http, scope="openid")
    w = post(http, mcp, INIT, weak.access)
    report.check(
        "B3 no inventree:read (no audience)", w.status_code in (401, 403), f"HTTP {w.status_code}"
    )

    if args.audience_only_scope:
        print("Token with the audience but without the required scope")
        aud_only = oauth.login(http, scope=f"openid {args.audience_only_scope}")
        r = post(http, mcp, INIT, aud_only.access)
        report.check(
            "B4 audience without scope",
            r.status_code == 403 and "insufficient_scope" in r.headers.get("www-authenticate", ""),
            f"HTTP {r.status_code}",
        )

    print("Refresh")
    refreshed = oauth.refresh(http, good)
    r = post(http, mcp, LIST, refreshed.access)
    report.check("C5 refresh-token grant", r.status_code == 200, f"HTTP {r.status_code}")

    if args.second_user:
        print("Second, non-allowlisted user")
        other = oauth.login(http, scope=f"openid {args.scope}", force_login=True)
        r = post(http, mcp, INIT, other.access)
        report.check("B5 unauthorised subject", r.status_code == 401, f"HTTP {r.status_code}")

    if args.pause_for_restart:
        input("  E4: run `docker compose restart inventree-mcp`, wait until healthy, press Enter ")
        r = post(http, mcp, LIST, refreshed.access)
        report.check(
            "E4 token issued before restart", r.status_code == 200, f"HTTP {r.status_code}"
        )

    if args.wait_for_expiry:
        delay = max(0.0, refreshed.expires_at - time.time()) + 45  # server leeway is 30 s
        print(f"  B6: waiting {int(delay)} s for the access token to expire …")
        time.sleep(delay)
        r = post(http, mcp, INIT, refreshed.access)
        report.check("B6 expired token", r.status_code == 401, f"HTTP {r.status_code}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OAuth operational verification.")
    parser.add_argument("--mcp-url", required=True, help="public MCP endpoint URL")
    parser.add_argument("--issuer", required=True, help="OAuth issuer URL")
    parser.add_argument("--client-id", default="inventree-mcp-verify")
    parser.add_argument("--port", type=int, default=53682)
    parser.add_argument("--scope", default="inventree:read")
    parser.add_argument("--confidential", action="store_true", help="prompt for a client secret")
    parser.add_argument("--audience-only-scope", default=None)
    parser.add_argument("--second-user", action="store_true")
    parser.add_argument("--pause-for-restart", action="store_true")
    parser.add_argument("--wait-for-expiry", action="store_true")
    parser.add_argument(
        "--write-mode",
        action="store_true",
        help="expect the 58-tool catalog of a server with INVENTREE_MCP_WRITE_ENABLED=true",
    )
    args = parser.parse_args(argv)
    for url in (args.mcp_url, args.issuer):
        if urllib.parse.urlsplit(url).scheme != "https":
            print("oauth_verify: URLs must be https", file=sys.stderr)
            return 3
    secret = getpass.getpass("client secret (input hidden): ") if args.confidential else None
    oauth = OAuth(args.issuer, args.client_id, args.port, args.mcp_url, client_secret=secret)
    report = Report()
    try:
        with httpx2.Client(trust_env=False, follow_redirects=False, timeout=30) as http:
            oauth.discover(http)
            run(args, http, oauth, report)
    except SetupError as exc:
        print(f"oauth_verify: {exc}", file=sys.stderr)
        return 3
    finally:
        oauth.client_secret = None
    print("RESULT " + ("PASS" if report.passed else "FAIL"))
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
