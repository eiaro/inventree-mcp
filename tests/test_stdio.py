"""Real stdio subprocess tests.

The server runs as ``python -m inventree_mcp`` in a child process with a minimal environment,
a synthetic token and a temporary working directory. Its InvenTree is a local HTTPS server
on 127.0.0.1 that serves only the API version endpoint, using a self-signed certificate
passed as ``INVENTREE_CA_BUNDLE``. The full chain is therefore real:

MCP client → stdio → server → access gate → HTTP client → TLS → synthetic InvenTree.

No production configuration, credentials or hosts are involved.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from .conftest import SENTINEL_TOKEN
from .inventree_fixtures import encode, info_payload

SENTINEL_FRAGMENT = SENTINEL_TOKEN.split("-", 2)[2]
_KEEP = {"PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE", "LANG"}
_BASE_TOOLS = [
    "get_server_info",
    "list_categories",
    "get_category",
    "get_category_parameters",
    "list_parameter_templates",
    "list_template_assignments",
    "get_selection_list",
    "search_parts",
    "get_part",
    "get_part_parameters",
    "get_part_stock",
    "list_stock_locations",
]
STDIO_TOOLS = [
    *_BASE_TOOLS[:7],
    "list_parameter_instances",
    "list_template_assignments_batch",
    *_BASE_TOOLS[7:],
    "list_selection_lists",
    "get_stock_location",
    "get_stock_item",
    "list_stock_items",
    "list_stock_history",
    "list_purchase_orders",
    "get_purchase_order",
    "list_purchase_order_lines",
    "list_purchase_order_history",
    "get_currencies",
    "list_sales_orders",
    "get_sales_order",
    "list_sales_order_records",
    "get_part_pricing",
    "list_part_prices",
    "get_part_requirements",
    "list_part_variants",
    "get_sourcing_dependencies",
    "list_companies",
    "get_company",
    "list_manufacturer_parts",
    "get_manufacturer_part",
    "list_supplier_parts",
    "get_supplier_part",
    "list_supplier_price_breaks",
    "list_bom_items",
    "get_bom_item",
    "where_used",
    "list_bom_substitutes",
    "get_bom_tree",
    "calculate_material_requirements",
    "list_build_orders",
    "get_build_order",
    "get_build_lines",
    "list_build_allocations",
    "list_build_stock",
]
#: Every transport exposes the same catalog.
READ_TOOLS = STDIO_TOOLS
WRITE_TOOLS = [
    "plan_structure_changes",
    "apply_structure_plan",
    "plan_part_parameter_values",
    "plan_parameter_changes",
    "plan_create_part",
    "plan_update_parts",
    "apply_write_plan",
    "verify_write_outcome",
]
ROUTES = {"/api/": encode(info_payload())}


def child_env(**extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key.upper() in _KEEP}
    env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"})
    env.update(extra)
    return env


def write_env_file(tmp_path: Path, port: int, cert: Path) -> Path:
    env_file = tmp_path / "test.env"
    env_file.write_text(
        f"INVENTREE_BASE_URL=https://localhost:{port}\n"
        f"INVENTREE_API_TOKEN={SENTINEL_TOKEN}\n"
        f"INVENTREE_CA_BUNDLE={cert}\n"
        "INVENTREE_MCP_LOG_LEVEL=DEBUG\n",
        encoding="utf-8",
    )
    return env_file


@contextmanager
def synthetic_inventree(tmp_path: Path) -> Iterator[tuple[int, Path, list[str | None], list[str]]]:
    pytest.importorskip("cryptography")
    from .tls_utils import loopback_https_server, write_self_signed

    cert, key = write_self_signed(tmp_path)
    paths: list[str] = []
    with loopback_https_server(cert, key, routes=ROUTES, paths_seen=paths) as (port, auth):
        yield port, cert, auth, paths


class RawSession:
    """Newline-delimited JSON-RPC over the child's pipes; stdout is read on a thread."""

    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process = process
        self.lines: queue.Queue[str] = queue.Queue()
        self.stdout_lines: list[str] = []
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()

    def _pump(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.stdout_lines.append(line)
            self.lines.put(line)

    def send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def request(self, request_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            message = json.loads(self.lines.get(timeout=30))
            if message.get("id") == request_id:
                return message  # type: ignore[no-any-return]


def start(*args: str, cwd: Path, env: dict[str, str]) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 - fixed interpreter and module
        [sys.executable, "-m", "inventree_mcp", *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        cwd=cwd,
        env=env,
    )


@pytest.mark.loopback
def test_stdio_session_over_raw_json_rpc(tmp_path: Path) -> None:
    with synthetic_inventree(tmp_path) as (port, cert, auth_seen, paths_seen):
        env_file = write_env_file(tmp_path, port, cert)
        process = start("--env-file", str(env_file), cwd=tmp_path, env=child_env())
        session = RawSession(process)
        try:
            init = session.request(
                1,
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "inventree-mcp-tests", "version": "0"},
                },
            )
            session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            tools = session.request(2, "tools/list", {})
            call = session.request(3, "tools/call", {"name": "get_server_info", "arguments": {}})
        finally:
            assert process.stdin is not None
            process.stdin.close()  # EOF: the server must stop by itself
        returncode = process.wait(timeout=30)
        assert process.stderr is not None
        stderr = process.stderr.read()
        process.stderr.close()
        session.reader.join(timeout=30)  # stdout reached EOF; all lines are collected
        assert process.stdout is not None
        process.stdout.close()

    assert returncode == 0, stderr
    assert init["result"]["serverInfo"]["name"] == "inventree-mcp"
    assert [tool["name"] for tool in tools["result"]["tools"]] == STDIO_TOOLS
    result = call["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["ordinary_operations_allowed"] is True
    assert result["structuredContent"]["compatibility_status"] == "verified"
    # The real HTTPS requests reached the synthetic InvenTree, with the token, and only the
    # API version endpoint was requested.
    assert paths_seen == ["/api/"]
    assert auth_seen == [f"Token {SENTINEL_TOKEN}"]
    # stdout carried nothing but JSON-RPC 2.0 messages.
    assert session.stdout_lines
    for line in session.stdout_lines:
        assert json.loads(line)["jsonrpc"] == "2.0"
    # Diagnostics went to stderr, without the token.
    assert "starting inventree-mcp" in stderr
    assert "tool get_server_info: finished" in stderr
    assert "InvenTree client closed" in stderr
    assert SENTINEL_FRAGMENT not in stderr
    assert SENTINEL_FRAGMENT not in "".join(session.stdout_lines)


@pytest.mark.loopback
@pytest.mark.anyio
async def test_stdio_with_the_sdk_client(tmp_path: Path) -> None:
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    with synthetic_inventree(tmp_path) as (port, cert, _, _):
        env_file = write_env_file(tmp_path, port, cert)
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "inventree_mcp", "--env-file", str(env_file)],
            env=child_env(),
            cwd=str(tmp_path),
        )
        async with Client(params) as client:
            tools = (await client.list_tools()).tools
            result = await client.call_tool("get_server_info", {})
    assert [tool.name for tool in tools] == STDIO_TOOLS
    assert result.is_error is False
    assert result.structured_content is not None
    assert result.structured_content["compatibility_status"] == "verified"


def test_invalid_configuration_exits_safely(tmp_path: Path) -> None:
    env = child_env(INVENTREE_API_TOKEN=SENTINEL_TOKEN)  # no INVENTREE_BASE_URL
    completed = subprocess.run(
        [sys.executable, "-m", "inventree_mcp"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        env=env,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 3
    assert completed.stdout == ""  # no malformed protocol output
    assert "inventree-mcp: Invalid configuration: INVENTREE_BASE_URL" in completed.stderr
    assert SENTINEL_FRAGMENT not in completed.stderr
    assert "Traceback" not in completed.stderr


def test_invalid_token_value_is_not_echoed(tmp_path: Path) -> None:
    env = child_env(
        INVENTREE_BASE_URL="https://inventree.test.invalid",
        INVENTREE_API_TOKEN=f"bad {SENTINEL_TOKEN}",
    )
    completed = subprocess.run(
        [sys.executable, "-m", "inventree_mcp"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        env=env,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 3
    assert completed.stdout == ""
    assert SENTINEL_FRAGMENT not in completed.stderr


def test_missing_env_file_is_a_usage_error(tmp_path: Path) -> None:
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "inventree_mcp", "--env-file", str(tmp_path / "absent.env")],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        env=child_env(),
        timeout=60,
        check=False,
    )
    assert completed.returncode == 2
    assert completed.stdout == ""
    assert "--env-file does not point to a readable file" in completed.stderr
    assert str(tmp_path) not in completed.stderr


def test_dotenv_in_the_working_directory_is_not_read(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "INVENTREE_BASE_URL=https://inventree.test.invalid\nINVENTREE_API_TOKEN=x\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, "-m", "inventree_mcp"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        env=child_env(),
        timeout=60,
        check=False,
    )
    assert completed.returncode == 3  # configuration missing: .env was not picked up
