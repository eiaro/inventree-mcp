"""Validated, credential-safe configuration (ADR-0004).

Settings are read from process environment variables and, only when explicitly requested,
from a dotenv file. Validation never contacts the network.

Credential safety:

* The token is stored as :class:`pydantic.SecretStr` and is never part of any message.
* ``hide_input_in_errors`` keeps input values out of pydantic's own error text.
* :func:`load_settings` converts validation failures into :class:`ConfigurationError`
  built only from field names and fixed messages, and suppresses exception chaining so
  that no traceback carries the original input.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    Field,
    PrivateAttr,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from inventree_mcp.errors import ConfigurationError

__all__ = [
    "LOOPBACK_HOSTS",
    "MAX_REQUEST_TIMEOUT_SECONDS",
    "Origin",
    "Settings",
    "load_settings",
    "normalise_base_url",
]

#: Hosts for which plain ``http://`` (and disabled TLS verification) may be configured.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

MAX_REQUEST_TIMEOUT_SECONDS = 300.0
_MAX_TOKEN_LENGTH = 4096
_MAX_TOKEN_FILE_BYTES = 64 * 1024
_DEFAULT_PORTS = {"https": 443, "http": 80}
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
# Characters that make a URL ambiguous or carry components we refuse (userinfo, query,
# fragment, percent-encoding, backslash path separators).
_FORBIDDEN_URL_CHARS = frozenset("\\%@?#")

# Environment variable names (ADR-0004). Field -> variable, used for error messages.
_ENV_NAMES = {
    "base_url": "INVENTREE_BASE_URL",
    "api_token": "INVENTREE_API_TOKEN",
    "api_token_file": "INVENTREE_API_TOKEN_FILE",
    "request_timeout": "INVENTREE_REQUEST_TIMEOUT",
    "verify_tls": "INVENTREE_VERIFY_TLS",
    "ca_bundle": "INVENTREE_CA_BUNDLE",
    "log_level": "INVENTREE_MCP_LOG_LEVEL",
    "write_enabled": "INVENTREE_MCP_WRITE_ENABLED",
}


@dataclass(frozen=True, slots=True)
class Origin:
    """The exact destination every request must target: scheme, host and effective port."""

    scheme: Literal["https", "http"]
    host: str  # lower-case; IPv6 without brackets
    port: int  # effective port (default port filled in)

    @property
    def is_loopback(self) -> bool:
        return self.host in LOOPBACK_HOSTS


def normalise_base_url(raw: str) -> tuple[str, Origin]:
    """Validate an InvenTree base URL and return its normalised form and origin.

    Accepted: ``https://host[:port][/]``, and ``http://`` only for :data:`LOOPBACK_HOSTS`.
    Rejected: surrounding whitespace, non-ASCII or control characters, userinfo, query,
    fragment, percent-encoding, backslashes, any path other than ``/`` (InvenTree under a
    sub-path is not supported), trailing-dot hosts, non-canonical IPv4 forms and port 0.

    Error messages never repeat the input, which may contain credentials (userinfo).
    """
    if not raw or raw != raw.strip():
        raise ValueError("must be a non-empty URL without surrounding whitespace")
    if not raw.isascii() or any(
        ord(c) < 0x21 or ord(c) == 0x7F or c in _FORBIDDEN_URL_CHARS for c in raw
    ):
        raise ValueError(
            "contains characters that are not allowed (whitespace, control or non-ASCII "
            "characters, '\\', '%', '@', '?', '#'); credentials, query strings and fragments "
            "must not be part of the URL"
        )
    try:
        # urlsplit's own errors can quote parts of the input; replace them with fixed text.
        parts = urlsplit(raw)
        _ = parts.hostname
    except ValueError:
        raise ValueError("is not a valid URL") from None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not raw.lower().startswith(f"{scheme}://"):
        raise ValueError("must be an absolute URL starting with https:// (or http:// for loopback)")
    if parts.path not in ("", "/"):
        raise ValueError("must not contain a path; InvenTree under a sub-path is not supported")
    host = parts.hostname
    if not host:
        raise ValueError("must contain a host name")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("contains an invalid port") from None
    if port == 0:
        raise ValueError("contains an invalid port")
    _validate_host(host, bracketed="[" in parts.netloc)

    if scheme == "http" and host not in LOOPBACK_HOSTS:
        raise ValueError("must use https:// (http:// is only allowed for localhost/loopback)")

    default_port = _DEFAULT_PORTS[scheme]
    effective_port = port if port is not None else default_port
    host_repr = f"[{host}]" if ":" in host else host
    port_repr = "" if effective_port == default_port else f":{effective_port}"
    normalised = f"{scheme}://{host_repr}{port_repr}"
    return normalised, Origin(scheme=scheme, host=host, port=effective_port)  # type: ignore[arg-type]


def _validate_host(host: str, *, bracketed: bool) -> None:
    if ":" in host:
        if not bracketed:
            raise ValueError("contains an invalid host")
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ValueError("contains an invalid IPv6 address") from None
        return
    if host.endswith("."):
        raise ValueError("host must not end with a dot")
    last_label = host.rsplit(".", 1)[-1]
    if last_label.isdigit() or last_label.startswith("0x"):
        # Numeric hosts (WHATWG treats a numeric last label as IPv4): only canonical
        # dotted-quad IPv4 is accepted, which rejects ambiguous forms like 127.1 or 0x7f.0.0.1.
        try:
            if str(ipaddress.IPv4Address(host)) != host:
                raise ValueError
        except ValueError:
            raise ValueError("contains a non-canonical or invalid IPv4 address") from None
        return
    if len(host) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in host.split(".")):
        raise ValueError("contains an invalid host name")


def _validate_token(value: str, source: str) -> str:
    if not value:
        raise ValueError(f"{source} is empty")
    if len(value) > _MAX_TOKEN_LENGTH:
        raise ValueError(f"{source} is too long")
    if any(not 0x21 <= ord(c) <= 0x7E for c in value):
        raise ValueError(f"{source} contains whitespace or non-printable characters")
    return value


def _read_token_file(raw_path: str) -> str:
    source = "the token file"
    if not raw_path:
        raise ValueError("INVENTREE_API_TOKEN_FILE is empty")
    path = Path(raw_path)
    try:
        if not path.is_file():
            raise ValueError("INVENTREE_API_TOKEN_FILE does not point to a readable file")
        if path.stat().st_size > _MAX_TOKEN_FILE_BYTES:
            raise ValueError(f"{source} is too large")
        data = path.read_bytes()
    except OSError:
        raise ValueError("INVENTREE_API_TOKEN_FILE could not be read") from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{source} is not valid UTF-8") from None
    # Policy: exactly one trailing line ending (as written by editors and `echo`) is removed.
    # Anything else (leading/inner whitespace, several newlines) is rejected, not trimmed.
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    return _validate_token(text, source)


class Settings(BaseSettings):
    """Application settings. Construct with :func:`load_settings`."""

    model_config = SettingsConfigDict(
        env_file=None,  # dotenv files are read only when explicitly requested
        extra="ignore",
        case_sensitive=False,
        hide_input_in_errors=True,
        frozen=True,
        populate_by_name=False,
    )

    base_url: str = Field(validation_alias="INVENTREE_BASE_URL")
    api_token: SecretStr | None = Field(default=None, validation_alias="INVENTREE_API_TOKEN")
    api_token_file: str | None = Field(default=None, validation_alias="INVENTREE_API_TOKEN_FILE")
    request_timeout: float = Field(
        default=30.0,
        gt=0,
        le=MAX_REQUEST_TIMEOUT_SECONDS,
        allow_inf_nan=False,
        validation_alias="INVENTREE_REQUEST_TIMEOUT",
    )
    verify_tls: bool = Field(default=True, validation_alias="INVENTREE_VERIFY_TLS")
    ca_bundle: str | None = Field(default=None, validation_alias="INVENTREE_CA_BUNDLE")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="INFO", validation_alias="INVENTREE_MCP_LOG_LEVEL"
    )

    write_enabled: bool = Field(default=False, validation_alias="INVENTREE_MCP_WRITE_ENABLED")

    _origin: Origin = PrivateAttr()
    _credential: SecretStr = PrivateAttr()

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        normalised, _ = normalise_base_url(value)
        return normalised

    @model_validator(mode="after")
    def _resolve(self) -> Self:
        # --- credential source: exactly one source, no silent precedence.
        has_env = self.api_token is not None
        has_file = self.api_token_file is not None
        if has_env and has_file:
            raise ValueError(
                "both INVENTREE_API_TOKEN and INVENTREE_API_TOKEN_FILE are set; set exactly one"
            )
        if not has_env and not has_file:
            raise ValueError(
                "no API token configured; set INVENTREE_API_TOKEN or INVENTREE_API_TOKEN_FILE"
            )
        if self.api_token is not None:
            token = _validate_token(self.api_token.get_secret_value(), "INVENTREE_API_TOKEN")
        else:
            token = _read_token_file(self.api_token_file or "")
        self._credential = SecretStr(token)

        # --- TLS policy
        _, origin = normalise_base_url(self.base_url)
        if self.ca_bundle is not None:
            if not self.verify_tls:
                raise ValueError(
                    "INVENTREE_CA_BUNDLE cannot be combined with INVENTREE_VERIFY_TLS=false"
                )
            if not self.ca_bundle or not Path(self.ca_bundle).is_file():
                raise ValueError("INVENTREE_CA_BUNDLE does not point to a readable file")
        if not self.verify_tls and origin.scheme == "https" and not origin.is_loopback:
            raise ValueError(
                "INVENTREE_VERIFY_TLS=false is only allowed for loopback hosts; "
                "use INVENTREE_CA_BUNDLE for a private certificate authority"
            )
        self._origin = origin
        return self

    @property
    def origin(self) -> Origin:
        return self._origin

    @property
    def credential(self) -> SecretStr:
        """The validated API token, whichever source it came from."""
        return self._credential


def load_settings(*, env_file: Path | None = None) -> Settings:
    """Load settings from the environment (and ``env_file`` if given).

    Raises :class:`ConfigurationError` with a credential-free summary.

    Credential safety: the error is raised *outside* the ``except`` block, so it carries neither
    ``__cause__`` nor ``__context__``. ``raise ... from None`` alone would only hide the
    pydantic ``ValidationError`` from traceback printing; it would stay reachable through
    ``__context__``, and its ``errors()`` would include the raw input (the token).
    """
    try:
        return Settings(_env_file=env_file)  # type: ignore[call-arg]
    except ValidationError as exc:
        problems = []
        for error in exc.errors(include_url=False, include_context=False, include_input=False):
            field = str(error["loc"][0]) if error["loc"] else ""
            name = _ENV_NAMES.get(field, field) or "configuration"
            message = error["msg"].removeprefix("Value error, ")
            problems.append(f"{name}: {message}")
        summary = "; ".join(problems) or "invalid configuration"
    raise ConfigurationError(f"Invalid configuration: {summary}")
