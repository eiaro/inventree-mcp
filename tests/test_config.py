"""Configuration validation and credential safety."""

from __future__ import annotations

import logging
import os
import sys
import traceback
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import ValidationError

from inventree_mcp.config import Settings, load_settings, normalise_base_url
from inventree_mcp.errors import ConfigurationError, ErrorCategory

from .conftest import SENTINEL_TOKEN, SYNTHETIC_BASE_URL

MakeSettings = Callable[..., Settings]


def _assert_no_secret(exc: BaseException) -> None:
    rendered = "".join(traceback.format_exception(exc))
    for text in (str(exc), repr(exc), rendered, *map(str, exc.args)):
        assert SENTINEL_TOKEN not in text
        assert "7f3c9a1e5b2d4f60" not in text  # unique fragment of the sentinel value


# ------------------------------------------------------------------ valid configuration


def test_valid_configuration_defaults(make_settings: MakeSettings) -> None:
    settings = make_settings()
    assert settings.base_url == SYNTHETIC_BASE_URL
    assert settings.credential.get_secret_value() == SENTINEL_TOKEN
    assert settings.request_timeout == 30.0
    assert settings.verify_tls is True
    assert settings.ca_bundle is None
    assert settings.log_level == "INFO"
    assert (settings.origin.scheme, settings.origin.host, settings.origin.port) == (
        "https",
        "inventree.test.invalid",
        443,
    )


def test_settings_reprs_do_not_reveal_token(make_settings: MakeSettings) -> None:
    settings = make_settings()
    for text in (
        repr(settings),
        str(settings),
        settings.model_dump_json(),
        str(settings.model_dump()),
    ):
        assert SENTINEL_TOKEN not in text


@pytest.mark.parametrize(
    ("raw", "expected", "port"),
    [
        ("https://inventree.example.com", "https://inventree.example.com", 443),
        ("https://inventree.example.com/", "https://inventree.example.com", 443),
        ("HTTPS://InvenTree.Example.COM", "https://inventree.example.com", 443),
        ("https://inventree.example.com:443", "https://inventree.example.com", 443),
        ("https://inventree.example.com:8443/", "https://inventree.example.com:8443", 8443),
        ("http://localhost:8000", "http://localhost:8000", 8000),
        ("http://127.0.0.1", "http://127.0.0.1", 80),
        ("http://[::1]:8080", "http://[::1]:8080", 8080),
        ("https://192.0.2.10", "https://192.0.2.10", 443),
    ],
)
def test_base_url_normalisation(raw: str, expected: str, port: int) -> None:
    normalised, origin = normalise_base_url(raw)
    assert normalised == expected
    assert origin.port == port


@pytest.mark.parametrize(
    "raw",
    [
        "",
        " https://inventree.example.com",
        "https://inventree.example.com ",
        "inventree.example.com",
        "//inventree.example.com",
        "ftp://inventree.example.com",
        "https:/inventree.example.com",
        "https:inventree.example.com",
        "http://inventree.example.com",  # http only for loopback
        "http://192.168.1.10",
        "https://user:pass@inventree.example.com",
        "https://inventree.example.com/?x=1",
        "https://inventree.example.com?",
        "https://inventree.example.com/#frag",
        "https://inventree.example.com/inventree/",  # sub-path not supported
        "https://inventree.example.com/api/",
        "https://inventree.example.com\\@evil.example",
        "https://inventree.example.com%2F@evil.example",
        "https://inventree.example.com.",
        "https://inventree.example.com:0",
        "https://inventree.example.com:99999",
        "https://inventree.example.com:abc",
        "https://127.1",
        "https://0x7f.0.0.1",
        "https://ïnventree.example.com",
        "https://inventree example.com",
        "https://inventree.example.com\n",
        "https://-bad-.example.com",
        "https://",
        "https://[::1",
    ],
)
def test_invalid_base_urls_are_rejected(raw: str) -> None:
    with pytest.raises(ValueError, match=r".+"):
        normalise_base_url(raw)


def test_url_error_does_not_echo_userinfo(make_settings: MakeSettings) -> None:
    with pytest.raises(ConfigurationError) as info:
        make_settings(INVENTREE_BASE_URL=f"https://admin:{SENTINEL_TOKEN}@inventree.example.com")
    assert "INVENTREE_BASE_URL" in str(info.value)
    _assert_no_secret(info.value)


# ------------------------------------------------------------------ missing / invalid values


def test_missing_base_url(make_settings: MakeSettings) -> None:
    with pytest.raises(ConfigurationError, match="INVENTREE_BASE_URL"):
        make_settings(INVENTREE_BASE_URL=None)


def test_configuration_error_category(make_settings: MakeSettings) -> None:
    with pytest.raises(ConfigurationError) as info:
        make_settings(INVENTREE_BASE_URL=None)
    assert info.value.category is ErrorCategory.CONFIGURATION
    # No chained ValidationError at all (not merely a suppressed one).
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


@pytest.mark.parametrize("value", ["0", "-1", "300.5", "nan", "inf", "abc", ""])
def test_invalid_timeouts(make_settings: MakeSettings, value: str) -> None:
    with pytest.raises(ConfigurationError, match="INVENTREE_REQUEST_TIMEOUT"):
        make_settings(INVENTREE_REQUEST_TIMEOUT=value)


@pytest.mark.parametrize(("value", "expected"), [("0.5", 0.5), ("30", 30.0), ("300", 300.0)])
def test_valid_timeouts(make_settings: MakeSettings, value: str, expected: float) -> None:
    assert make_settings(INVENTREE_REQUEST_TIMEOUT=value).request_timeout == expected


def test_invalid_log_level(make_settings: MakeSettings) -> None:
    with pytest.raises(ConfigurationError, match="INVENTREE_MCP_LOG_LEVEL"):
        make_settings(INVENTREE_MCP_LOG_LEVEL="LOUD")


# ------------------------------------------------------------------ credential sources


def test_token_from_environment(make_settings: MakeSettings) -> None:
    assert make_settings().credential.get_secret_value() == SENTINEL_TOKEN


def test_neither_token_source(make_settings: MakeSettings) -> None:
    with pytest.raises(ConfigurationError, match="no API token configured"):
        make_settings(INVENTREE_API_TOKEN=None)


def test_both_token_sources_rejected(make_settings: MakeSettings, tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text(SENTINEL_TOKEN, encoding="utf-8")
    with pytest.raises(ConfigurationError, match="set exactly one") as info:
        make_settings(INVENTREE_API_TOKEN_FILE=str(token_file))
    _assert_no_secret(info.value)


def test_empty_token_rejected(make_settings: MakeSettings) -> None:
    with pytest.raises(ConfigurationError, match="INVENTREE_API_TOKEN is empty"):
        make_settings(INVENTREE_API_TOKEN="")


@pytest.mark.parametrize(
    "token",
    [f" {SENTINEL_TOKEN}", f"{SENTINEL_TOKEN} ", f"{SENTINEL_TOKEN}\n", "inv-a b", "inv-ä"],
)
def test_token_with_whitespace_or_non_ascii_rejected(
    make_settings: MakeSettings, token: str
) -> None:
    with pytest.raises(ConfigurationError, match="whitespace or non-printable") as info:
        make_settings(INVENTREE_API_TOKEN=token)
    _assert_no_secret(info.value)


def test_token_too_long(make_settings: MakeSettings) -> None:
    with pytest.raises(ConfigurationError, match="too long"):
        make_settings(INVENTREE_API_TOKEN="x" * 4097)


@pytest.mark.parametrize(
    "content", [SENTINEL_TOKEN, f"{SENTINEL_TOKEN}\n", f"{SENTINEL_TOKEN}\r\n"]
)
def test_token_from_file_strips_one_line_ending(
    make_settings: MakeSettings, tmp_path: Path, content: str
) -> None:
    token_file = tmp_path / "token"
    token_file.write_bytes(content.encode("utf-8"))
    settings = make_settings(INVENTREE_API_TOKEN=None, INVENTREE_API_TOKEN_FILE=str(token_file))
    assert settings.credential.get_secret_value() == SENTINEL_TOKEN
    assert settings.api_token is None


@pytest.mark.parametrize(
    "content",
    [b"", b"\n", f"{SENTINEL_TOKEN}\n\n".encode(), f" {SENTINEL_TOKEN}".encode(), b"\xff\xfe"],
)
def test_bad_token_file_content_rejected(
    make_settings: MakeSettings, tmp_path: Path, content: bytes
) -> None:
    token_file = tmp_path / "token"
    token_file.write_bytes(content)
    with pytest.raises(ConfigurationError, match=r"INVENTREE_API_TOKEN_FILE|token file") as info:
        make_settings(INVENTREE_API_TOKEN=None, INVENTREE_API_TOKEN_FILE=str(token_file))
    _assert_no_secret(info.value)


def test_missing_token_file(make_settings: MakeSettings, tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="readable file"):
        make_settings(INVENTREE_API_TOKEN=None, INVENTREE_API_TOKEN_FILE=str(tmp_path / "absent"))


def test_token_file_is_directory(make_settings: MakeSettings, tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="readable file"):
        make_settings(INVENTREE_API_TOKEN=None, INVENTREE_API_TOKEN_FILE=str(tmp_path))


def test_empty_token_file_setting(make_settings: MakeSettings) -> None:
    with pytest.raises(ConfigurationError, match="INVENTREE_API_TOKEN_FILE is empty"):
        make_settings(INVENTREE_API_TOKEN=None, INVENTREE_API_TOKEN_FILE="")


def test_unreadable_token_file(
    make_settings: MakeSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "token"
    token_file.write_text(SENTINEL_TOKEN, encoding="utf-8")

    def denied(self: Path) -> bytes:
        raise PermissionError(f"denied: {SENTINEL_TOKEN}")

    monkeypatch.setattr(Path, "read_bytes", denied)
    with pytest.raises(ConfigurationError, match="could not be read") as info:
        make_settings(INVENTREE_API_TOKEN=None, INVENTREE_API_TOKEN_FILE=str(token_file))
    _assert_no_secret(info.value)


def test_oversized_token_file(make_settings: MakeSettings, tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_bytes(b"x" * (64 * 1024 + 1))
    with pytest.raises(ConfigurationError, match="too large"):
        make_settings(INVENTREE_API_TOKEN=None, INVENTREE_API_TOKEN_FILE=str(token_file))


# ------------------------------------------------------------------ TLS settings


def test_tls_verification_disable_rejected_for_remote_host(make_settings: MakeSettings) -> None:
    with pytest.raises(ConfigurationError, match="only allowed for loopback"):
        make_settings(INVENTREE_VERIFY_TLS="false")


def test_tls_verification_disable_allowed_for_loopback(make_settings: MakeSettings) -> None:
    settings = make_settings(
        INVENTREE_BASE_URL="https://localhost:8443", INVENTREE_VERIFY_TLS="false"
    )
    assert settings.verify_tls is False


def test_ca_bundle_must_exist(make_settings: MakeSettings, tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="INVENTREE_CA_BUNDLE"):
        make_settings(INVENTREE_CA_BUNDLE=str(tmp_path / "missing.pem"))


def test_ca_bundle_conflicts_with_disabled_verification(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    bundle = tmp_path / "ca.pem"
    bundle.write_text("placeholder", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="cannot be combined"):
        make_settings(
            INVENTREE_BASE_URL="https://localhost",
            INVENTREE_CA_BUNDLE=str(bundle),
            INVENTREE_VERIFY_TLS="false",
        )


# ------------------------------------------------------------------ credential-safe errors


def test_direct_validation_error_hides_input(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even bypassing load_settings, pydantic's own error text must not echo inputs."""
    monkeypatch.setenv("INVENTREE_BASE_URL", f"https://u:{SENTINEL_TOKEN}@x.example.com")
    monkeypatch.setenv("INVENTREE_API_TOKEN", SENTINEL_TOKEN)
    with pytest.raises(ValidationError) as info:
        Settings()  # type: ignore[call-arg]
    _assert_no_secret(info.value)
    assert all("input" not in e for e in info.value.errors(include_input=False))


def test_configuration_errors_are_not_logged_with_secrets(
    make_settings: MakeSettings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ConfigurationError) as info:
        make_settings(INVENTREE_API_TOKEN=f"{SENTINEL_TOKEN} x")
    logging.getLogger("test").error("configuration failed: %s", info.value)
    assert SENTINEL_TOKEN not in caplog.text


# ------------------------------------------------------------------ isolation


def test_dotenv_in_working_directory_is_ignored(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        f"INVENTREE_BASE_URL={SYNTHETIC_BASE_URL}\nINVENTREE_API_TOKEN={SENTINEL_TOKEN}\n",
        encoding="utf-8",
    )
    assert Path.cwd() == tmp_path
    with pytest.raises(ConfigurationError, match="INVENTREE_BASE_URL"):
        load_settings()


def test_explicit_env_file_is_read(tmp_path: Path) -> None:
    env_file = tmp_path / "custom.env"
    env_file.write_text(
        f"INVENTREE_BASE_URL={SYNTHETIC_BASE_URL}\nINVENTREE_API_TOKEN={SENTINEL_TOKEN}\n",
        encoding="utf-8",
    )
    assert load_settings(env_file=env_file).base_url == SYNTHETIC_BASE_URL


def test_settings_never_read_dotenv_implicitly() -> None:
    assert Settings.model_config.get("env_file") is None


def test_test_environment_has_no_inherited_inventree_variables() -> None:
    import os

    assert not [name for name in os.environ if name.upper().startswith("INVENTREE_")]


@pytest.mark.parametrize(
    "raw", ["https://[::g]", "https://[fe80::1%25eth0]", "https://[127.0.0.1]"]
)
def test_invalid_bracketed_hosts(raw: str) -> None:
    with pytest.raises(ValueError, match=r".+"):
        normalise_base_url(raw)


def test_malformed_url_errors_use_fixed_text(make_settings: MakeSettings) -> None:
    with pytest.raises(ConfigurationError) as info:
        make_settings(INVENTREE_BASE_URL="https://[::zz-marker]")
    assert "zz-marker" not in str(info.value)


# ------------------------------------------------------------- POSIX file permissions


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_token_file_with_owner_only_permissions_is_read(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    token_file = tmp_path / "token"
    token_file.write_text(f"{SENTINEL_TOKEN}\n", encoding="utf-8")
    token_file.chmod(0o600)
    settings = make_settings(INVENTREE_API_TOKEN=None, INVENTREE_API_TOKEN_FILE=str(token_file))
    assert settings.credential.get_secret_value() == SENTINEL_TOKEN


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_unreadable_token_file_is_a_safe_configuration_error(
    make_settings: MakeSettings, tmp_path: Path
) -> None:
    if os.geteuid() == 0:  # type: ignore[attr-defined,unused-ignore]
        pytest.skip("root bypasses file permission bits")
    token_file = tmp_path / "token"
    token_file.write_text(SENTINEL_TOKEN, encoding="utf-8")
    token_file.chmod(0o000)
    try:
        with pytest.raises(ConfigurationError, match="could not be read") as info:
            make_settings(INVENTREE_API_TOKEN=None, INVENTREE_API_TOKEN_FILE=str(token_file))
        _assert_no_secret(info.value)
        assert str(token_file) not in str(info.value)
    finally:
        token_file.chmod(0o600)
