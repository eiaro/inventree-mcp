"""Provider-neutral JWT access-token validation. Implements the SDK's TokenVerifier.

A token is accepted only if all of these hold:

1. its JWS header names an allowed asymmetric algorithm and a ``kid`` present in the
   issuer's JWKS (fetched over https from the configured URL, never from the token);
2. the signature verifies with that key, and the key's own ``alg`` (if any) matches;
3. ``iss`` equals the configured issuer exactly;
4. ``aud`` contains the configured resource (the canonical MCP URL, RFC 8707);
5. ``exp`` is in the future and ``nbf``/``iat`` are not in the future (30 s leeway);
6. ``sub`` is on the explicit allowlist: authentication alone grants nothing.

Scopes are taken from ``scope`` (space-separated) or ``scp`` (list) and returned to the SDK,
whose RequireAuthMiddleware enforces the required scope (403 ``insufficient_scope``).
Rejections return ``None`` (401 ``invalid_token``); the reason is logged as a fixed
category, never with the token.

JWKS caching is bounded: keys are reused for ``refresh_interval`` seconds; an unknown
``kid`` triggers at most one refetch per ``min_refetch_interval`` (key rotation without a
refetch storm); stale keys are kept no longer than ``max_stale``. Responses are read with
a size limit, without redirects or proxy environment variables.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any, Final

import anyio
import httpx2
import jwt
from mcp.server.auth.provider import AccessToken

__all__ = ["JwksCache", "JwtTokenVerifier", "TokenRejectedError"]

logger = logging.getLogger(__name__)

MAX_JWKS_BYTES: Final = 256 * 1024
MAX_TOKEN_LENGTH: Final = 16 * 1024
LEEWAY_SECONDS: Final = 30


class TokenRejectedError(Exception):
    """Internal: a fixed rejection category, safe to log."""


class JwksCache:
    """Fetches and caches the issuer's JSON Web Key Set."""

    def __init__(
        self,
        jwks_url: str,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        verify: str | bool = True,
        refresh_interval: float = 600.0,
        min_refetch_interval: float = 30.0,
        max_stale: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url = jwks_url
        self._client = httpx2.AsyncClient(
            transport=transport,
            verify=verify,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx2.Timeout(10.0),
        )
        self._refresh_interval = refresh_interval
        self._min_refetch_interval = min_refetch_interval
        self._max_stale = max_stale
        self._clock = clock
        self._keys: dict[str, tuple[jwt.PyJWK, str | None]] = {}
        self._fetched_at: float | None = None
        self._last_attempt: float | None = None
        self._lock = anyio.Lock()
        self.fetches = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def key(self, kid: str) -> tuple[jwt.PyJWK, str | None]:
        """Return the key for ``kid`` and the ``alg`` its JWK declares (if any)."""
        now = self._clock()
        fresh = self._fetched_at is not None and now - self._fetched_at < self._refresh_interval
        if kid in self._keys and fresh:
            return self._keys[kid]
        async with self._lock:
            now = self._clock()
            may_fetch = (
                self._last_attempt is None or now - self._last_attempt >= self._min_refetch_interval
            )
            if may_fetch and (kid not in self._keys or not fresh):
                self._last_attempt = now
                await self._refresh()
            stale = self._fetched_at is None or self._clock() - self._fetched_at > self._max_stale
            if stale:
                self._keys = {}
            if kid not in self._keys:
                raise TokenRejectedError("unknown signing key")
            return self._keys[kid]

    async def _refresh(self) -> None:
        self.fetches += 1
        document: Any = None
        failure: str | None
        try:
            async with self._client.stream("GET", self._url) as response:
                if response.status_code != httpx2.codes.OK:
                    logger.warning("JWKS fetch failed: HTTP %d", response.status_code)
                    return
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_JWKS_BYTES:
                        logger.warning("JWKS fetch failed: response too large")
                        return
            document = json.loads(body)
        except (httpx2.HTTPError, ValueError) as exc:
            failure = type(exc).__name__
        else:
            failure = None
        if failure is not None:
            logger.warning("JWKS fetch failed: %s", failure)
            return
        keys: dict[str, tuple[jwt.PyJWK, str | None]] = {}
        entries = document.get("keys") if isinstance(document, dict) else None
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict) or entry.get("use", "sig") != "sig":
                continue
            kid = entry.get("kid")
            if not isinstance(kid, str) or not kid:
                continue
            try:
                declared = entry.get("alg")
                keys[kid] = (jwt.PyJWK(entry), declared if isinstance(declared, str) else None)
            except (jwt.PyJWKError, jwt.InvalidKeyError, ValueError, TypeError):
                continue  # unsupported key type: ignored, never trusted
        if not keys:
            logger.warning("JWKS fetch failed: no usable signing keys")
            return
        self._keys = keys
        self._fetched_at = self._clock()


def _scopes(claims: Mapping[str, Any]) -> list[str]:
    scope = claims.get("scope")
    if isinstance(scope, str):
        return scope.split()
    scp = claims.get("scp")
    if isinstance(scp, list) and all(isinstance(item, str) for item in scp):
        return list(scp)
    return []


class JwtTokenVerifier:
    """The SDK ``TokenVerifier`` for audience-bound JWT access tokens."""

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        allowed_subjects: frozenset[str],
        allowed_algorithms: frozenset[str],
        jwks: JwksCache,
    ) -> None:
        self._issuer = issuer
        self._audience = audience
        self._subjects = allowed_subjects
        self._algorithms = allowed_algorithms
        self._jwks = jwks

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            access = await self._verify(token)
        except TokenRejectedError as exc:
            reason: str | None = str(exc)
        else:
            reason = None
        if reason is not None:
            logger.info("access token rejected: %s", reason)
            return None
        return access

    async def _verify(self, token: str) -> AccessToken:
        if not token or len(token) > MAX_TOKEN_LENGTH:
            raise TokenRejectedError("malformed token")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            header = None
        if not isinstance(header, dict):
            raise TokenRejectedError("malformed token")
        algorithm, kid = header.get("alg"), header.get("kid")
        if not isinstance(algorithm, str) or algorithm not in self._algorithms:
            raise TokenRejectedError("algorithm not allowed")
        if not isinstance(kid, str) or not kid:
            raise TokenRejectedError("missing key id")
        key, declared = await self._jwks.key(kid)
        if declared is not None and declared != algorithm:
            raise TokenRejectedError("algorithm does not match key")
        claims = self._decode(token, key, algorithm)
        subject = claims.get("sub")
        if not isinstance(subject, str) or subject not in self._subjects:
            raise TokenRejectedError("subject not authorised")
        client_id = claims.get("azp") or claims.get("client_id") or ""
        expires = claims.get("exp")
        return AccessToken(
            token=token,
            client_id=client_id if isinstance(client_id, str) else "",
            scopes=_scopes(claims),
            expires_at=int(expires) if isinstance(expires, int | float) else None,
            resource=self._audience,
            subject=subject,
            claims={"iss": claims.get("iss")},
        )

    def _decode(self, token: str, key: jwt.PyJWK, algorithm: str) -> dict[str, Any]:
        failure: str | None = None
        claims: dict[str, Any] = {}
        try:
            claims = jwt.decode(
                token,
                key=key.key,
                algorithms=[algorithm],
                audience=self._audience,
                issuer=self._issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud", "sub"], "verify_iat": True},
            )
        except jwt.ExpiredSignatureError:
            failure = "token expired"
        except jwt.ImmatureSignatureError:
            failure = "token not yet valid"
        except jwt.InvalidAudienceError:
            failure = "wrong audience"
        except jwt.InvalidIssuerError:
            failure = "wrong issuer"
        except jwt.MissingRequiredClaimError:
            failure = "missing required claim"
        except jwt.InvalidSignatureError:
            failure = "invalid signature"
        except jwt.PyJWTError:
            failure = "invalid token"
        if failure is not None:
            raise TokenRejectedError(failure)
        return claims
