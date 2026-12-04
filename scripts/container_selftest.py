"""In-image MCP self-test. Runs *inside* the built container image.

``scripts/container_smoke.py`` passes this file's source to the image's Python with
``python -c``, so the runtime image needs no test files. It can also run locally against an
installed ``inventree-mcp`` (``tests/test_container_selftest.py`` does that).

What it does, entirely on the loopback interface (the container runs with ``--network none``):

1. Creates a throwaway self-signed certificate (``cryptography``, a transitive runtime
   dependency of ``mcp``) and a synthetic HTTPS InvenTree on ``127.0.0.1``. The synthetic
   server answers only the API version endpoint, with invented InvenTree 1.7.4 / API 570
   payloads.
2. Starts the installed ``inventree-mcp`` entry point as a stdio child, with a synthetic token
   and ``INVENTREE_CA_BUNDLE`` pointing to the throwaway certificate.
3. Negotiates MCP over raw newline-delimited JSON-RPC in default and write modes:
   ``initialize``, ``tools/list`` and ``tools/call get_server_info``.
4. Closes stdin and requires a clean exit (status 0), stdout made of JSON-RPC only, the
   expected local tools, a verified compatibility status, only the API version path
   requested, and no token in stdout or stderr.

It prints one JSON summary line and exits 0 on success, 1 on failure. No production host,
configuration or credential is involved.
"""

from __future__ import annotations

import datetime
import json
import os
import queue
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar, Final

EXPECTED_TOOLS: Final = [
    "get_server_info",
    "list_categories",
    "get_category",
    "get_category_parameters",
    "list_parameter_templates",
    "list_template_assignments",
    "get_selection_list",
    "list_parameter_instances",
    "list_template_assignments_batch",
    "search_parts",
    "get_part",
    "get_part_parameters",
    "get_part_stock",
    "list_stock_locations",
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
EXPECTED_WRITE_TOOLS: Final = [
    "plan_structure_changes",
    "apply_structure_plan",
    "plan_part_parameter_values",
    "plan_parameter_changes",
    "plan_create_part",
    "plan_update_parts",
    "apply_write_plan",
    "verify_write_outcome",
]
#: Synthetic, never a real credential. Its distinctive middle part is searched for in output.
SYNTHETIC_TOKEN: Final = "inv-SELFTEST-4b1d7e2a9c6f3058-SYNTHETIC"  # noqa: S105 - synthetic
TOKEN_FRAGMENT: Final = "4b1d7e2a9c6f3058"  # noqa: S105 - synthetic
PROTOCOL_VERSION: Final = "2025-11-25"
TIMEOUT: Final = 30.0


def info_payload() -> dict[str, Any]:
    """Invented ``GET /api/`` response for a non-staff user (InvenTree 1.7.4, API 570)."""
    return {
        "server": "InvenTree",
        "id": "synthetic-selftest-instance",
        "version": "1.7.4",
        "instance": "Synthetic Self-Test Instance",
        "apiVersion": 570,
        "worker_running": True,
        "worker_count": 1,
        "worker_pending_tasks": 0,
        "plugins_enabled": False,
        "plugins_install_disabled": True,
        "email_configured": False,
        "debug_mode": False,
        "docker_mode": True,
        "default_locale": "en-us",
        "customize": {
            "logo": "",
            "splash": "",
            "login_message": None,
            "navbar_message": None,
            "disable_theme_storage": False,
        },
        "active_plugins": [],
        "system_health": None,
        "database": None,
        "platform": None,
        "installer": None,
        "target": None,
        "django_admin": None,
        "settings": {
            "sso_enabled": False,
            "sso_registration": False,
            "registration_enabled": False,
            "password_forgotten_enabled": False,
        },
        "system_state": {"cors_allow_all": False},
    }


def write_self_signed(directory: Path) -> tuple[Path, Path]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + datetime.timedelta(hours=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "cert.pem"
    key_path = directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class _Handler(BaseHTTPRequestHandler):
    routes: ClassVar[dict[str, bytes]] = {}
    paths: ClassVar[list[str]] = []
    authorization: ClassVar[list[str | None]] = []

    def do_GET(self) -> None:
        type(self).paths.append(self.path)
        type(self).authorization.append(self.headers.get("Authorization"))
        body = type(self).routes.get(self.path)
        status = 200 if body is not None else 404
        payload = body if body is not None else b'{"detail": "Not found."}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class _Session:
    """Newline-delimited JSON-RPC over the child's pipes; stdout is read on a thread."""

    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process = process
        self.queue: queue.Queue[str] = queue.Queue()
        self.stdout_lines: list[str] = []
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()

    def _pump(self) -> None:
        stdout = self.process.stdout
        if stdout is None:
            return
        for line in stdout:
            self.stdout_lines.append(line)
            self.queue.put(line)

    def send(self, message: dict[str, Any]) -> None:
        stdin = self.process.stdin
        if stdin is None:
            raise RuntimeError("child stdin is not a pipe")
        stdin.write(json.dumps(message) + "\n")
        stdin.flush()

    def request(self, request_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            message = json.loads(self.queue.get(timeout=TIMEOUT))
            if isinstance(message, dict) and message.get("id") == request_id:
                return message


def _server_command() -> list[str]:
    found = shutil.which("inventree-mcp")
    if found is None:
        raise RuntimeError("the inventree-mcp entry point is not on PATH")
    return [found]


def run(*, write_enabled: bool = False) -> dict[str, Any]:
    failures: list[str] = []
    summary: dict[str, Any] = {"check": "container-selftest", "failures": failures}
    with tempfile.TemporaryDirectory(prefix="inventree-mcp-selftest-") as raw_dir:
        directory = Path(raw_dir)
        cert, key = write_self_signed(directory)
        handler: type[_Handler] = type(
            "Handler",
            (_Handler,),
            {
                "routes": {
                    "/api/": json.dumps(info_payload()).encode(),
                },
                "paths": [],
                "authorization": [],
            },
        )
        httpd = HTTPServer(("127.0.0.1", 0), handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        port = httpd.server_address[1]
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(directory),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "INVENTREE_BASE_URL": f"https://localhost:{port}",
            "INVENTREE_API_TOKEN": SYNTHETIC_TOKEN,
            "INVENTREE_CA_BUNDLE": str(cert),
            "INVENTREE_MCP_LOG_LEVEL": "INFO",
        }
        if write_enabled:
            env["INVENTREE_MCP_WRITE_ENABLED"] = "true"
        for name in ("SYSTEMROOT", "TEMP", "TMP"):  # needed only when run on Windows
            if name in os.environ:
                env[name] = os.environ[name]
        process = subprocess.Popen(  # noqa: S603 - the installed entry point, fixed arguments
            _server_command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=directory,
            env=env,
        )
        session = _Session(process)
        init: dict[str, Any] = {}
        tools: dict[str, Any] = {}
        call: dict[str, Any] = {}
        try:
            init = session.request(
                1,
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "inventree-mcp-container-selftest", "version": "0"},
                },
            )
            session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            tools = session.request(2, "tools/list", {})
            call = session.request(3, "tools/call", {"name": "get_server_info", "arguments": {}})
        except (queue.Empty, json.JSONDecodeError, OSError) as exc:
            failures.append(f"protocol exchange failed: {type(exc).__name__}")
        finally:
            if process.stdin is not None:
                process.stdin.close()  # EOF: the server must stop by itself
        try:
            returncode: int | None = process.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            returncode = None
            failures.append("server did not stop after stdin was closed")
        stderr = process.stderr.read() if process.stderr is not None else ""
        session.reader.join(timeout=TIMEOUT)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    summary["exit_status"] = returncode
    if returncode != 0:
        failures.append(f"server exit status {returncode}, expected 0")
    server_info = init.get("result", {}).get("serverInfo", {})
    summary["server_name"] = server_info.get("name")
    summary["server_version"] = server_info.get("version")
    summary["protocol_version"] = init.get("result", {}).get("protocolVersion")
    if server_info.get("name") != "inventree-mcp":
        failures.append("initialize did not identify inventree-mcp")
    names = [tool.get("name") for tool in tools.get("result", {}).get("tools", [])]
    summary["tools"] = len(names)
    expected_tools = EXPECTED_TOOLS + (EXPECTED_WRITE_TOOLS if write_enabled else [])
    if names != expected_tools:
        failures.append("tools/list does not return exactly the expected local tools")
    result = call.get("result", {})
    structured = result.get("structuredContent") or {}
    summary["get_server_info_error"] = result.get("isError")
    summary["compatibility_status"] = structured.get("compatibility_status")
    if result.get("isError") is not False:
        failures.append("get_server_info returned an error")
    if structured.get("compatibility_status") != "verified":
        failures.append("compatibility status is not verified")
    if structured.get("ordinary_operations_allowed") is not True:
        failures.append("ordinary operations are not allowed for the synthetic account")
    paths = list(handler.paths)
    summary["upstream_paths"] = paths
    if paths != ["/api/"]:
        failures.append("unexpected upstream requests")
    if handler.authorization != [f"Token {SYNTHETIC_TOKEN}"] * len(paths):
        failures.append("the synthetic token was not sent as expected")
    non_protocol = 0
    for line in session.stdout_lines:
        try:
            if json.loads(line).get("jsonrpc") != "2.0":
                non_protocol += 1
        except (json.JSONDecodeError, AttributeError):
            non_protocol += 1
    summary["stdout_lines"] = len(session.stdout_lines)
    summary["stdout_non_protocol_lines"] = non_protocol
    if not session.stdout_lines or non_protocol:
        failures.append("stdout carried something other than JSON-RPC messages")
    output = "".join(session.stdout_lines) + stderr
    if TOKEN_FRAGMENT in output:
        failures.append("the synthetic token appeared in the server output")
    if "starting inventree-mcp" not in stderr:
        failures.append("the startup diagnostic was not written to stderr")
    summary["passed"] = not failures
    return summary


def main() -> int:
    try:
        summary = run()
        write_summary = run(write_enabled=True)
        summary["write_mode"] = write_summary
        if not write_summary["passed"]:
            summary["failures"].append("write-mode self-test failed")
            summary["passed"] = False
    except Exception as exc:  # report any failure as a summary line
        summary = {
            "check": "container-selftest",
            "passed": False,
            "failures": [f"self-test crashed: {type(exc).__name__}"],
        }
    print(json.dumps(summary, sort_keys=True))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
