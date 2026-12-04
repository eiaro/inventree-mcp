"""Test isolation self-checks and security controls under ``python -O``.

The ``-O`` checks run in a fresh interpreter started with ``-O`` so they do not depend on
pytest's assertion rewriting: the child script uses explicit ``if``/``raise SystemExit``.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path

import httpx2
import pytest

from inventree_mcp.client import Endpoint, InvenTreeClient
from inventree_mcp.config import Settings
from inventree_mcp.errors import InvenTreeConnectionError

from .conftest import SENTINEL_TOKEN, NetworkBlockedError

MakeSettings = Callable[..., Settings]
pytestmark = pytest.mark.anyio


def test_network_guard_blocks_dns_and_connect() -> None:
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo("inventree.example.com", 443)
    with pytest.raises(NetworkBlockedError):
        socket.create_connection(("192.0.2.1", 443), timeout=1)
    sock = socket.socket()
    try:
        with pytest.raises(NetworkBlockedError):
            sock.connect(("127.0.0.1", 9))
    finally:
        sock.close()


async def test_network_guard_stops_real_client_requests(make_settings: MakeSettings) -> None:
    async with InvenTreeClient(make_settings(INVENTREE_BASE_URL="http://127.0.0.1:9")) as client:
        with pytest.raises((NetworkBlockedError, InvenTreeConnectionError, ExceptionGroup)) as info:
            await client.get_json(Endpoint.API_ROOT)
    chain: list[BaseException] = []
    stack: list[BaseException] = [info.value]
    while stack:
        current = stack.pop()
        chain.append(current)
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        stack.extend(e for e in (current.__cause__, current.__context__) if e is not None)
    assert any(isinstance(e, NetworkBlockedError) for e in chain)


_OPTIMISED_SCRIPT = textwrap.dedent(
    """
    import asyncio, sys
    import httpx2
    from inventree_mcp.config import load_settings
    from inventree_mcp.client import Endpoint, InvenTreeClient, check_destination
    from inventree_mcp.errors import (
        ConfigurationError, RedirectNotAllowedError, SecurityPolicyError,
    )

    if sys.flags.optimize < 1:
        raise SystemExit("FAIL: not running with -O")
    try:
        assert False
    except AssertionError:
        raise SystemExit("FAIL: assert statements are active")

    sent = []

    def handler(request):
        sent.append(request)
        if request.url.raw_path == b"/api/":
            return httpx2.Response(302, headers={"Location": "https://evil.example/"})
        return httpx2.Response(200, headers={"Content-Type": "application/json"}, content=b"{}")

    async def main():
        settings = load_settings()
        client = InvenTreeClient(settings, transport=httpx2.MockTransport(handler))
        results = []
        # 1. Non-GET method refused before sending.
        request = client._http.build_request("DELETE", settings.base_url + "/api/")
        try:
            await client._send(request, Endpoint.API_ROOT)
            results.append("method:NOT-ENFORCED")
        except SecurityPolicyError:
            results.append("method:ok")
        # 2. Non-allowlisted path refused.
        try:
            part_url = httpx2.URL(settings.base_url + "/api/part/")
            check_destination(part_url, settings.origin, Endpoint.API_ROOT)
            results.append("allowlist:NOT-ENFORCED")
        except SecurityPolicyError:
            results.append("allowlist:ok")
        # 3. Foreign origin refused and no token attached.
        foreign = client._http.build_request("GET", "https://evil.example/api/")
        try:
            await client._send(foreign, Endpoint.API_ROOT)
            results.append("origin:NOT-ENFORCED")
        except SecurityPolicyError:
            attached = "authorization" in foreign.headers
            results.append("origin:TOKEN-ATTACHED" if attached else "origin:ok")
        # 4. Non-endpoint argument refused.
        try:
            await client.get_json("/api/")
            results.append("endpoint-type:NOT-ENFORCED")
        except SecurityPolicyError:
            results.append("endpoint-type:ok")
        # 5. Redirect refused.
        try:
            await client.get_json(Endpoint.API_ROOT)
            results.append("redirect:NOT-ENFORCED")
        except RedirectNotAllowedError:
            results.append("redirect:ok")
        await client.aclose()
        return results

    results = asyncio.run(main())
    # Nothing but the redirecting API request may have reached the transport.
    if [r.url.raw_path for r in sent] != [b"/api/"]:
        raise SystemExit(f"FAIL: unexpected requests sent: {[str(r.url) for r in sent]}")
    from inventree_mcp.access import CompatibilityCheck
    from inventree_mcp.errors import IncompatibleVersionError

    def compatibility_handler(request):
        return httpx2.Response(
            200,
            headers={"Content-Type": "application/json"},
            stream=httpx2.ByteStream(
                b'{"server":"InvenTree","version":"1.8.0","apiVersion":571}'
            ),
        )

    # 11-13. Retries, budget and pagination.
    from inventree_mcp.budget import OperationBudget
    from inventree_mcp.errors import AuthenticationError, RequestBudgetExhaustedError
    from inventree_mcp.pagination import PaginationLimits, paginate
    from inventree_mcp.retry import RetryPolicy, with_retries

    async def bounded_execution_checks():
        out = []
        calls = []

        async def auth_failure():
            calls.append(1)
            raise AuthenticationError("401")

        async def no_sleep(seconds):
            return None

        try:
            await with_retries(auth_failure, budget=OperationBudget(), policy=RetryPolicy(),
                               description="/api/x/", sleep=no_sleep)
        except AuthenticationError:
            pass
        out.append("no-auth-retry:ok" if calls == [1] else "no-auth-retry:NOT-ENFORCED")
        budget = OperationBudget(max_requests=1)
        budget.consume_request()
        try:
            budget.consume_request()
            out.append("request-cap:NOT-ENFORCED")
        except RequestBudgetExhaustedError:
            out.append("request-cap:ok")
        pages = []

        async def fetch(offset, limit):
            pages.append(offset)
            if len(pages) == 2:
                raise AuthenticationError("401")
            return {"count": 20, "next": "https://evil.example/", "previous": None,
                    "results": [{"pk": offset + i} for i in range(1, 11)]}

        try:
            await paginate(fetch, budget=OperationBudget(), ordering_guaranteed=True,
                           limits=PaginationLimits(page_size=10))
            out.append("no-partial-on-auth-failure:NOT-ENFORCED")
        except AuthenticationError:
            out.append("no-partial-on-auth-failure:ok")
        return out

    results.extend(asyncio.run(bounded_execution_checks()))

    # Budget substitution and unsupported API versions are refused.
    from inventree_mcp.budget import operation_budget

    async def server_boundary_checks():
        out = []
        client = InvenTreeClient(
            load_settings(), transport=httpx2.MockTransport(compatibility_handler)
        )
        with operation_budget(max_requests=1):
            try:
                await client.get_json(Endpoint.API_ROOT, budget=OperationBudget(max_requests=30))
                out.append("budget-substitution:NOT-ENFORCED")
            except SecurityPolicyError:
                out.append("budget-substitution:ok")
        compatibility = CompatibilityCheck(client)
        try:
            await compatibility.require_verified(budget=OperationBudget())
            out.append("newer-api:NOT-ENFORCED")
        except IncompatibleVersionError:
            out.append("newer-api:ok")
        await client.aclose()
        return out

    results.extend(asyncio.run(server_boundary_checks()))

    # 16. Path-template identifiers and exact template paths.
    settings_base = load_settings().base_url
    template_ok = True
    for bad in (True, 0, -1, "5", 5.0):
        try:
            Endpoint.CATEGORY_DETAIL.resolve(bad)
            template_ok = False
        except SecurityPolicyError:
            pass
    try:
        url = httpx2.URL(settings_base + "/api/part/category/5/../../user/")
        check_destination(url, load_settings().origin, Endpoint.CATEGORY_DETAIL,
                          "/api/part/category/5/")
        template_ok = False
    except SecurityPolicyError:
        pass
    results.append("path-template:ok" if template_ok else "path-template:NOT-ENFORCED")

    # 17. Native parameter-filter names are pattern-checked.
    from inventree_mcp.client import _validate_params
    filter_ok = True
    for bad in ("parameter_5_regex", "parameter_0", "parameter_5x", "export"):
        try:
            _validate_params(Endpoint.PART_LIST, {bad: "1"})
            filter_ok = False
        except SecurityPolicyError:
            pass
    _validate_params(Endpoint.PART_LIST, {"parameter_5_gte": "100nF"})
    results.append("parameter-filters:ok" if filter_ok else "parameter-filters:NOT-ENFORCED")
    # 6. Conflicting credential sources still rejected.
    import os
    os.environ["INVENTREE_API_TOKEN_FILE"] = os.environ["TOKEN_FILE_PATH"]
    try:
        load_settings()
        results.append("credential-sources:NOT-ENFORCED")
    except ConfigurationError as exc:
        leaked = os.environ["INVENTREE_API_TOKEN"] in str(exc)
        results.append("credential-sources:LEAK" if leaked else "credential-sources:ok")
    print(" ".join(results))
    if any(not r.endswith(":ok") for r in results):
        raise SystemExit("FAIL")
    """
)


def test_security_controls_hold_under_python_optimise(tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text(SENTINEL_TOKEN, encoding="utf-8")
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE"}
    }
    env.update(
        {
            "INVENTREE_BASE_URL": "https://inventree.test.invalid",
            "INVENTREE_API_TOKEN": SENTINEL_TOKEN,
            "TOKEN_FILE_PATH": str(token_file),
            "PYTHONIOENCODING": "utf-8",
        }
    )
    completed = subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, "-O", "-c", _OPTIMISED_SCRIPT],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout.split() == [
        "method:ok",
        "allowlist:ok",
        "origin:ok",
        "endpoint-type:ok",
        "redirect:ok",
        "no-auth-retry:ok",
        "request-cap:ok",
        "no-partial-on-auth-failure:ok",
        "budget-substitution:ok",
        "newer-api:ok",
        "path-template:ok",
        "parameter-filters:ok",
        "credential-sources:ok",
    ]
    assert SENTINEL_TOKEN not in completed.stdout + completed.stderr


def test_httpx2_version_is_the_verified_release() -> None:
    """Behaviour in this suite was verified against httpx2 2.17.x."""
    assert httpx2.__version__.startswith("2.17.")


# ------------------------------------------------------------------- account isolation


def test_allowlist_is_exactly_the_approved_set() -> None:
    """Only endpoint-verified GET endpoints are allowlisted."""
    assert {(e.path, e.value.takes_id, e.value.allowed_params) for e in Endpoint} == {
        ("/api/", False, frozenset()),
        (
            "/api/part/category/",
            False,
            frozenset(
                {"limit", "offset", "ordering", "parent", "cascade", "search", "path_detail"}
            ),
        ),
        ("/api/part/category/{id}/", True, frozenset({"path_detail"})),
        (
            "/api/part/category/parameters/",
            False,
            frozenset({"limit", "offset", "category", "fetch_parent"}),
        ),
        (
            "/api/parameter/template/",
            False,
            frozenset({"limit", "offset", "ordering", "search", "for_model", "enabled"}),
        ),
        (
            "/api/part/",
            False,
            frozenset(
                {
                    "limit",
                    "offset",
                    "ordering",
                    "search",
                    "IPN",
                    "category",
                    "cascade",
                    "active",
                    "path_detail",
                    "variant_of",
                    "ancestor",
                    "is_template",
                }
            ),
        ),
        ("/api/part/{id}/", True, frozenset({"path_detail"})),
        ("/api/part/{id}/requirements/", True, frozenset()),
        ("/api/order/so-line/", False, frozenset({"limit", "offset", "part", "order"})),
        ("/api/order/so-line/{id}/", True, frozenset()),
        ("/api/order/so/shipment/", False, frozenset({"limit", "offset", "order"})),
        ("/api/order/so/shipment/{id}/", True, frozenset()),
        (
            "/api/order/so-allocation/",
            False,
            frozenset({"limit", "offset", "order", "shipment", "line"}),
        ),
        ("/api/order/so-allocation/{id}/", True, frozenset()),
        ("/api/order/so-extra-line/", False, frozenset({"limit", "offset", "order"})),
        (
            "/api/audit/",
            False,
            frozenset(
                {"limit", "offset", "model_type", "model_id", "include_children", "ordering"}
            ),
        ),
        ("/api/order/so/", False, frozenset({"limit", "offset", "customer", "search", "status"})),
        ("/api/order/so/{id}/", True, frozenset()),
        ("/api/settings/global/SALESORDER_SHIPMENT_REQUIRES_CHECK/", False, frozenset()),
        ("/api/order/ro/", False, frozenset({"limit", "offset", "customer"})),
        (
            "/api/parameter/",
            False,
            frozenset({"limit", "offset", "ordering", "model_type", "model_id", "template"}),
        ),
        (
            "/api/stock/",
            False,
            frozenset(
                {
                    "limit",
                    "offset",
                    "part",
                    "include_variants",
                    "in_stock",
                    "category",
                    "search",
                    "status",
                    "parent",
                    "location_detail",
                    "purchase_order",
                    "sales_order",
                    "supplier_part",
                    "manufacturer_part",
                    "company",
                    "customer",
                    "location",
                    "cascade",
                    "path_detail",
                    "build",
                    "consumed_by",
                }
            ),
        ),
        ("/api/stock/{id}/", True, frozenset({"path_detail"})),
        ("/api/stock/location/{id}/", True, frozenset({"path_detail"})),
        (
            "/api/order/po/",
            False,
            frozenset(
                {
                    "limit",
                    "offset",
                    "search",
                    "supplier",
                    "supplier_part",
                    "status",
                    "part",
                    "ordering",
                }
            ),
        ),
        ("/api/order/po/{id}/", True, frozenset()),
        ("/api/order/po-extra-line/", False, frozenset({"limit", "offset", "order"})),
        (
            "/api/order/po-line/",
            False,
            frozenset({"limit", "offset", "order", "part", "base_part", "received"}),
        ),
        ("/api/order/po-line/{id}/", True, frozenset()),
        ("/api/settings/global/CURRENCY_CODES/", False, frozenset()),
        ("/api/currency/exchange/", False, frozenset()),
        (
            "/api/audit/",
            False,
            frozenset({"limit", "offset", "model_type", "model_id", "include_children"}),
        ),
        (
            "/api/audit/",
            False,
            frozenset(
                {"limit", "offset", "model_type", "model_id", "include_children", "event_type"}
            ),
        ),
        (
            "/api/stock/location/",
            False,
            frozenset(
                {"limit", "offset", "ordering", "parent", "cascade", "search", "path_detail"}
            ),
        ),
        ("/api/part/category/parameters/{id}/", True, frozenset()),
        ("/api/selection/", False, frozenset({"limit", "offset", "ordering", "choices"})),
        ("/api/selection/{id}/", True, frozenset()),
        ("/api/parameter/template/{id}/", True, frozenset()),
        (
            "/api/company/",
            False,
            frozenset({"limit", "offset", "search", "active", "is_manufacturer", "is_supplier"}),
        ),
        ("/api/company/{id}/", True, frozenset()),
        ("/api/company/price-break/", False, frozenset({"limit", "offset", "part", "supplier"})),
        ("/api/company/price-break/{id}/", True, frozenset()),
        ("/api/pricing/part/{id}/", True, frozenset()),
        ("/api/pricing/internal-price/", False, frozenset({"limit", "offset", "part"})),
        ("/api/pricing/internal-price/{id}/", True, frozenset()),
        ("/api/pricing/sale-price/", False, frozenset({"limit", "offset", "part"})),
        ("/api/pricing/sale-price/{id}/", True, frozenset()),
        ("/api/company/contact/", False, frozenset({"limit", "offset", "company"})),
        ("/api/company/address/", False, frozenset({"limit", "offset", "company"})),
        ("/api/attachment/", False, frozenset({"limit", "offset", "model_type", "model_id"})),
        ("/api/instance-info/", False, frozenset({"model_type", "model_id"})),
        (
            "/api/company/part/manufacturer/",
            False,
            frozenset({"limit", "offset", "search", "part", "manufacturer", "MPN"}),
        ),
        ("/api/company/part/manufacturer/{id}/", True, frozenset()),
        (
            "/api/company/part/",
            False,
            frozenset(
                {
                    "limit",
                    "offset",
                    "search",
                    "part",
                    "supplier",
                    "manufacturer_part",
                    "MPN",
                    "SKU",
                    "active",
                }
            ),
        ),
        ("/api/company/part/{id}/", True, frozenset()),
        (
            "/api/bom/",
            False,
            frozenset(
                {"limit", "offset", "part", "uses", "part_detail", "sub_part_detail", "substitutes"}
            ),
        ),
        (
            "/api/bom/{id}/",
            True,
            frozenset({"part_detail", "sub_part_detail", "substitutes"}),
        ),
        ("/api/bom/substitute/", False, frozenset({"limit", "offset", "bom_item", "part"})),
        ("/api/bom/substitute/{id}/", True, frozenset()),
        (
            "/api/build/",
            False,
            frozenset(
                {
                    "limit",
                    "offset",
                    "part",
                    "status",
                    "outstanding",
                    "overdue",
                    "parent",
                    "search",
                    "reference",
                    "part_detail",
                }
            ),
        ),
        ("/api/build/{id}/", True, frozenset({"part_detail"})),
        (
            "/api/build/line/",
            False,
            frozenset(
                {
                    "limit",
                    "offset",
                    "build",
                    "part_detail",
                    "allocations",
                    "bom_item",
                    "order_outstanding",
                }
            ),
        ),
        (
            "/api/build/item/",
            False,
            frozenset({"limit", "offset", "build", "build_line", "part_detail"}),
        ),
    }
    # Only the part list has a name pattern: exactly the native parameter filters.
    assert [e for e in Endpoint if e.value.param_name_pattern] == [Endpoint.PART_LIST]
    # No endpoint accepts the data-export trigger (DataExportViewMixin side effect).
    assert all("export" not in e.value.allowed_params for e in Endpoint)


def test_fixtures_contain_no_credentials_or_real_hosts() -> None:
    fixtures = Path(__file__).with_name("inventree_fixtures.py").read_text(encoding="utf-8")
    from .inventree_fixtures import info_payload

    payloads = repr(info_payload())
    for text in (fixtures, payloads):
        assert SENTINEL_TOKEN not in text
        assert "Token " not in text
        # Every host named in a fixture is a reserved example name (RFC 2606) or loopback.
        for host in re.findall(r"[a-z][a-z0-9+.-]*://([^/:\"'\s]+)", text.lower()):
            assert (
                host in {"localhost", "127.0.0.1"}
                or host.endswith((".example", ".example.com", ".example.test", ".test", ".invalid"))
                or host in {"example.com", "example.test"}
            ), host


def test_no_dotenv_is_read_by_default(make_settings: MakeSettings, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("INVENTREE_API_TOKEN=from-dotenv-file\n", encoding="utf-8")
    settings = make_settings()
    assert settings.credential.get_secret_value() == SENTINEL_TOKEN
