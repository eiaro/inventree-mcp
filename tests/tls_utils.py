"""Test-only TLS helpers: a throwaway self-signed certificate and a loopback HTTPS server.

Requires the ``cryptography`` package, which is present as a transitive dependency of
``mcp`` (via ``pyjwt[crypto]``). Tests that use this module skip if it is unavailable.
"""

from __future__ import annotations

import datetime
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def write_self_signed(directory: Path, host: str = "localhost") -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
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


_DEFAULT_BODY = b'{"server": "InvenTree", "apiVersion": 570, "quantity": 0.1}'


class _JSONHandler(BaseHTTPRequestHandler):
    received_authorization: ClassVar[list[str | None]] = []
    received_paths: ClassVar[list[str]] = []
    routes: ClassVar[dict[str, bytes] | None] = None

    def do_GET(self) -> None:
        type(self).received_authorization.append(self.headers.get("Authorization"))
        type(self).received_paths.append(self.path)
        routes = type(self).routes
        body = _DEFAULT_BODY if routes is None else routes.get(self.path, b'{"detail": "x"}')
        self.send_response(200 if routes is None or self.path in routes else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


@contextmanager
def loopback_https_server(
    cert_path: Path,
    key_path: Path,
    *,
    routes: dict[str, bytes] | None = None,
    paths_seen: list[str] | None = None,
) -> Iterator[tuple[int, list[str | None]]]:
    """Serve JSON over HTTPS on 127.0.0.1; yields (port, auth headers seen).

    Without ``routes`` every path returns a fixed document. With ``routes`` (path -> body),
    unknown paths return 404. ``paths_seen`` collects the requested paths.
    """
    seen: list[str | None] = []
    handler = type(
        "Handler",
        (_JSONHandler,),
        {
            "received_authorization": seen,
            "received_paths": paths_seen if paths_seen is not None else [],
            "routes": routes,
        },
    )
    server = HTTPServer(("127.0.0.1", 0), handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
