"""Remote (Streamable HTTP) settings. Loaded only when the HTTP transport is selected.

Provider-neutral: any OAuth 2.1 / OIDC authorization server that issues signed JWT access
tokens with a configurable audience works. Keycloak is the documented example
(docs/remote-access.md), but nothing here depends on Keycloak.

Fail-closed rules: every authentication setting is required, all external URLs
must be https, the JWKS URL must share the issuer's origin, and the subject allowlist must
not be empty. There is no unauthenticated remote mode.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Annotated, Final, Self
from urllib.parse import urlsplit

from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from inventree_mcp.errors import ConfigurationError

__all__ = ["DEFAULT_REQUIRED_SCOPE", "RemoteSettings", "load_remote_settings"]

DEFAULT_REQUIRED_SCOPE: Final = "inventree:read"
_SCOPE: Final = re.compile(r"[\x21\x23-\x5B\x5D-\x7E]{1,128}")  # RFC 6749 scope-token
_SUBJECT: Final = re.compile(r"[\x21-\x7E]{1,255}")
_ENV_NAMES: Final = {
    "public_url": "INVENTREE_MCP_PUBLIC_URL",
    "issuer": "INVENTREE_MCP_OAUTH_ISSUER",
    "jwks_url": "INVENTREE_MCP_OAUTH_JWKS_URL",
    "audience": "INVENTREE_MCP_OAUTH_AUDIENCE",
    "required_scope": "INVENTREE_MCP_OAUTH_REQUIRED_SCOPE",
    "allowed_subjects": "INVENTREE_MCP_OAUTH_ALLOWED_SUBJECTS",
    "allowed_algorithms": "INVENTREE_MCP_OAUTH_ALGORITHMS",
    "oauth_ca_bundle": "INVENTREE_MCP_OAUTH_CA_BUNDLE",
    "host": "INVENTREE_MCP_HTTP_HOST",
    "port": "INVENTREE_MCP_HTTP_PORT",
    "allowed_origins": "INVENTREE_MCP_HTTP_ALLOWED_ORIGINS",
    "trusted_proxies": "INVENTREE_MCP_HTTP_TRUSTED_PROXIES",
    "max_concurrent_requests": "INVENTREE_MCP_HTTP_MAX_CONCURRENT_REQUESTS",
    "rate_limit_per_minute": "INVENTREE_MCP_HTTP_RATE_LIMIT_PER_MINUTE",
}
SUPPORTED_ALGORITHMS: Final = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
)


def _https_url(value: str, name: str, *, path_required: bool = False) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"{name} must be an absolute https URL")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError(f"{name} must not contain credentials, a query or a fragment")
    if path_required and parts.path in ("", "/"):
        raise ValueError(f"{name} must include the endpoint path")
    return value


def _split(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class RemoteSettings(BaseSettings):
    """Settings for ``--transport http``. Construct with :func:`load_remote_settings`."""

    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        case_sensitive=False,
        hide_input_in_errors=True,
        frozen=True,
        populate_by_name=False,
    )

    # The canonical MCP endpoint: the RFC 8707 resource and RFC 9728 `resource`.
    public_url: str = Field(validation_alias="INVENTREE_MCP_PUBLIC_URL")
    issuer: str = Field(validation_alias="INVENTREE_MCP_OAUTH_ISSUER")
    jwks_url: str = Field(validation_alias="INVENTREE_MCP_OAUTH_JWKS_URL")
    audience: str | None = Field(default=None, validation_alias="INVENTREE_MCP_OAUTH_AUDIENCE")
    required_scope: str = Field(
        default=DEFAULT_REQUIRED_SCOPE, validation_alias="INVENTREE_MCP_OAUTH_REQUIRED_SCOPE"
    )
    allowed_subjects: Annotated[frozenset[str], NoDecode] = Field(
        validation_alias="INVENTREE_MCP_OAUTH_ALLOWED_SUBJECTS"
    )
    allowed_algorithms: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset({"RS256", "PS256", "ES256"}),
        validation_alias="INVENTREE_MCP_OAUTH_ALGORITHMS",
    )
    oauth_ca_bundle: str | None = Field(
        default=None, validation_alias="INVENTREE_MCP_OAUTH_CA_BUNDLE"
    )
    host: str = Field(default="127.0.0.1", validation_alias="INVENTREE_MCP_HTTP_HOST")
    port: int = Field(default=8000, ge=1, le=65535, validation_alias="INVENTREE_MCP_HTTP_PORT")
    allowed_origins: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset(), validation_alias="INVENTREE_MCP_HTTP_ALLOWED_ORIGINS"
    )
    trusted_proxies: Annotated[frozenset[str], NoDecode] = Field(
        default=frozenset(), validation_alias="INVENTREE_MCP_HTTP_TRUSTED_PROXIES"
    )
    max_concurrent_requests: int = Field(
        default=8, ge=1, le=256, validation_alias="INVENTREE_MCP_HTTP_MAX_CONCURRENT_REQUESTS"
    )
    rate_limit_per_minute: int = Field(
        default=120, ge=1, le=100_000, validation_alias="INVENTREE_MCP_HTTP_RATE_LIMIT_PER_MINUTE"
    )

    @field_validator(
        "allowed_subjects",
        "allowed_algorithms",
        "allowed_origins",
        "trusted_proxies",
        mode="before",
    )
    @classmethod
    def _comma_separated(cls, value: object) -> object:
        return _split(value)

    @model_validator(mode="after")
    def _check(self) -> Self:
        _https_url(self.public_url, "INVENTREE_MCP_PUBLIC_URL", path_required=True)
        _https_url(self.issuer, "INVENTREE_MCP_OAUTH_ISSUER")
        _https_url(self.jwks_url, "INVENTREE_MCP_OAUTH_JWKS_URL", path_required=True)
        if self.audience is not None:
            _https_url(self.audience, "INVENTREE_MCP_OAUTH_AUDIENCE", path_required=True)
        issuer, jwks = urlsplit(self.issuer), urlsplit(self.jwks_url)
        if (issuer.hostname, issuer.port) != (jwks.hostname, jwks.port):
            raise ValueError("INVENTREE_MCP_OAUTH_JWKS_URL must be on the issuer's host")
        if not _SCOPE.fullmatch(self.required_scope):
            raise ValueError("INVENTREE_MCP_OAUTH_REQUIRED_SCOPE is not a valid scope")
        if not self.allowed_subjects:
            raise ValueError("INVENTREE_MCP_OAUTH_ALLOWED_SUBJECTS must list at least one subject")
        if not all(_SUBJECT.fullmatch(subject) for subject in self.allowed_subjects):
            raise ValueError("INVENTREE_MCP_OAUTH_ALLOWED_SUBJECTS contains an invalid subject")
        if not self.allowed_algorithms or not self.allowed_algorithms <= SUPPORTED_ALGORITHMS:
            raise ValueError(
                "INVENTREE_MCP_OAUTH_ALGORITHMS must list asymmetric JWS algorithms only"
            )
        for origin in self.allowed_origins:
            parts = urlsplit(origin)
            if parts.scheme not in ("https", "http") or not parts.hostname or parts.path:
                raise ValueError(
                    "INVENTREE_MCP_HTTP_ALLOWED_ORIGINS must list scheme://host[:port] origins"
                )
        for proxy in self.trusted_proxies:
            try:
                ipaddress.ip_network(proxy, strict=False)
            except ValueError:
                raise ValueError(
                    "INVENTREE_MCP_HTTP_TRUSTED_PROXIES must list IP addresses or networks"
                ) from None
        if self.oauth_ca_bundle is not None and not Path(self.oauth_ca_bundle).is_file():
            raise ValueError("INVENTREE_MCP_OAUTH_CA_BUNDLE does not point to a readable file")
        return self

    @property
    def resource(self) -> str:
        """The audience every access token must carry (default: the public MCP URL)."""
        return self.audience or self.public_url

    @property
    def public_host(self) -> str:
        """The Host header value expected from clients (via the reverse proxy)."""
        return urlsplit(self.public_url).netloc


def load_remote_settings(*, env_file: Path | None = None) -> RemoteSettings:
    """Load remote settings from the environment (and ``env_file``); safe errors."""
    try:
        return RemoteSettings(_env_file=env_file)  # type: ignore[call-arg]
    except ValidationError as exc:
        problems = []
        for error in exc.errors(include_url=False, include_context=False, include_input=False):
            field = str(error["loc"][0]) if error["loc"] else ""
            name = _ENV_NAMES.get(field, field) or "configuration"
            problems.append(f"{name}: {error['msg'].removeprefix('Value error, ')}")
        summary = "; ".join(problems) or "invalid remote configuration"
    raise ConfigurationError(f"Invalid remote configuration: {summary}")
