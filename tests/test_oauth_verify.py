"""scripts/oauth_verify.py: PKCE, callback validation and the check logic, offline."""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "oauth_verify.py"
ISSUER = "https://auth.example.test/realms/example"
MCP = "https://mcp.example.test/mcp"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("oauth_verify", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["oauth_verify"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def ov() -> ModuleType:
    return load()


def test_pkce_is_s256(ov: ModuleType) -> None:
    verifier, challenge = ov.pkce_pair()
    assert 43 <= len(verifier) <= 128
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    assert challenge == expected.decode().rstrip("=")


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ({"state": ["other"], "code": ["c"]}, "state"),
        ({"code": ["c"]}, "state"),
        ({"state": ["s"], "iss": ["https://evil.example"], "code": ["c"]}, "issuer"),
        ({"state": ["s"], "error": ["access_denied"]}, "authorization failed"),
        ({"state": ["s"]}, "no code"),
    ],
)
def test_callback_validation(ov: ModuleType, query: dict[str, list[str]], message: str) -> None:
    with pytest.raises(ov.SetupError, match=message):
        ov.check_callback(query, state="s", issuer=ISSUER)


def test_callback_accepts_matching_state_and_issuer(ov: ModuleType) -> None:
    assert (
        ov.check_callback(
            {"state": ["s"], "iss": [ISSUER], "code": ["c1"]}, state="s", issuer=ISSUER
        )
        == "c1"
    )


def _jwt(scope: str, aud: list[str]) -> str:
    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256'})}.{part({'aud': aud, 'scope': scope})}.SIGNATURE-SECRET"


GOOD = _jwt("openid inventree:read", [MCP, "account"])
TOOL_COUNT: dict[str, int] = {"count": 50}  # tools listed by the fake server
WEAK = _jwt("openid", ["account"])
REFRESHED = _jwt("openid inventree:read", [MCP])


def server(request: httpx2.Request) -> httpx2.Response:
    """A well-behaved deployment: the responses the checks expect."""
    url = str(request.url)
    if url.endswith("/healthz"):
        return httpx2.Response(200, json={"status": "ok"})
    if "oauth-protected-resource" in url:
        return httpx2.Response(
            200,
            json={
                "resource": MCP,
                "authorization_servers": [ISSUER],
                "scopes_supported": ["inventree:read"],
            },
        )
    if request.method in ("GET", "DELETE"):
        return httpx2.Response(405)
    auth = request.headers.get("authorization", "")
    challenge = {"www-authenticate": 'Bearer resource_metadata="x"'}
    if auth not in (f"Bearer {GOOD}", f"Bearer {REFRESHED}"):
        return httpx2.Response(401, headers=challenge)
    if request.headers.get("origin"):
        return httpx2.Response(403)
    method = json.loads(request.content)["method"]
    if method == "tools/list":
        tools = [{"name": "get_server_info", "description": "parts, part parameters, stock items"}]
        tools += [{"name": f"t{i}", "description": ""} for i in range(TOOL_COUNT["count"] - 1)]
        return httpx2.Response(200, json={"result": {"tools": tools}})
    if method == "tools/call":
        content = {"ordinary_operations_allowed": True, "compatibility_status": "verified"}
        return httpx2.Response(200, json={"result": {"structuredContent": content}})
    return httpx2.Response(200, json={"result": {}})


@pytest.mark.parametrize(("write_mode", "count"), [(False, 50), (True, 58)])
def test_checks_pass_against_a_correct_deployment_and_never_print_tokens(
    ov: ModuleType,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    write_mode: bool,
    count: int,
) -> None:
    monkeypatch.setitem(TOOL_COUNT, "count", count)

    class FakeOAuth(ov.OAuth):  # type: ignore[name-defined,misc]
        def login(self, http: Any, *, scope: str, force_login: bool = False) -> Any:
            return ov.Tokens(GOOD if "inventree:read" in scope else WEAK, "refresh-secret", 0.0)

        def refresh(self, http: Any, tokens: Any) -> Any:
            return ov.Tokens(REFRESHED, None, 0.0)

    args = argparse.Namespace(
        mcp_url=MCP,
        issuer=ISSUER,
        scope="inventree:read",
        audience_only_scope=None,
        second_user=False,
        pause_for_restart=False,
        wait_for_expiry=False,
        write_mode=write_mode,
    )
    report = ov.Report()
    with httpx2.Client(transport=httpx2.MockTransport(server)) as http:
        ov.run(args, http, FakeOAuth(ISSUER, "client", 53682, MCP), report)
    output = capsys.readouterr().out
    assert report.passed, report.results
    names = [name for name, _, _ in report.results]
    assert "R1 get_server_info description" in names
    assert "R2 GET /mcp" in names
    assert "C5 refresh-token grant" in names
    for secret in ("SIGNATURE-SECRET", "refresh-secret"):
        assert secret not in output


def test_catalog_size_must_match_the_server_mode(
    ov: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeOAuth(ov.OAuth):  # type: ignore[name-defined,misc]
        def login(self, http: Any, *, scope: str, force_login: bool = False) -> Any:
            return ov.Tokens(GOOD if "inventree:read" in scope else WEAK, "refresh-secret", 0.0)

        def refresh(self, http: Any, tokens: Any) -> Any:
            return ov.Tokens(REFRESHED, None, 0.0)

    monkeypatch.setitem(TOOL_COUNT, "count", 50)
    args = argparse.Namespace(
        mcp_url=MCP,
        issuer=ISSUER,
        scope="inventree:read",
        audience_only_scope=None,
        second_user=False,
        pause_for_restart=False,
        wait_for_expiry=False,
        write_mode=True,
    )
    report = ov.Report()
    with httpx2.Client(transport=httpx2.MockTransport(server)) as http:
        ov.run(args, http, FakeOAuth(ISSUER, "client", 53682, MCP), report)
    failed = [name for name, ok, _ in report.results if not ok]
    assert failed == ["C1 tools/list"]


def test_https_is_required(ov: ModuleType) -> None:
    assert ov.main(["--mcp-url", "http://mcp.example.test/mcp", "--issuer", ISSUER]) == 3
