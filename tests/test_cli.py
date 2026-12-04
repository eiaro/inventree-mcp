"""Command line and logging configuration, in process.

The stdio subprocess tests cover the real process. These tests pin down the exit paths and
the logging set-up, and check that nothing reaches stdout.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from inventree_mcp import __main__ as cli
from inventree_mcp.server import configure_logging

from .conftest import SENTINEL_TOKEN, SYNTHETIC_BASE_URL

SENTINEL_FRAGMENT = SENTINEL_TOKEN.split("-", 2)[2]


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)
    logging.captureWarnings(False)
    for name in ("httpx2", "httpcore2", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.NOTSET)


def test_invalid_configuration_exit_status(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.run([]) == cli.EXIT_CONFIGURATION
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("inventree-mcp: Invalid configuration: INVENTREE_BASE_URL")


def test_missing_env_file_exit_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.run(["--env-file", str(tmp_path / "absent.env")]) == cli.EXIT_USAGE
    out, err = capsys.readouterr()
    assert out == ""
    assert "absent.env" not in err


def test_unknown_option_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        cli.run(["--listen", "0.0.0.0:80"])  # not an option (listener settings are env-only)
    assert info.value.code == 2
    assert capsys.readouterr().out == ""


@pytest.mark.usefixtures("restore_logging")
def test_valid_start_runs_stdio_and_logs_to_stderr_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env_file = tmp_path / "test.env"
    env_file.write_text(
        f"INVENTREE_BASE_URL={SYNTHETIC_BASE_URL}\nINVENTREE_API_TOKEN={SENTINEL_TOKEN}\n",
        encoding="utf-8",
    )
    transports: list[str] = []

    class FakeServer:
        def run(self, transport: str) -> None:
            transports.append(transport)

    import inventree_mcp.server as server_module

    monkeypatch.setattr(server_module, "create_server", lambda settings: FakeServer())
    assert cli.run(["--env-file", str(env_file)]) == cli.EXIT_OK
    assert transports == ["stdio"]
    out, err = capsys.readouterr()
    assert out == ""
    assert "starting inventree-mcp" in err
    assert SENTINEL_FRAGMENT not in err


@pytest.mark.usefixtures("restore_logging")
def test_keyboard_interrupt_exit_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("INVENTREE_BASE_URL", SYNTHETIC_BASE_URL)
    monkeypatch.setenv("INVENTREE_API_TOKEN", SENTINEL_TOKEN)

    class InterruptedServer:
        def run(self, transport: str) -> None:
            raise KeyboardInterrupt

    import inventree_mcp.server as server_module

    monkeypatch.setattr(server_module, "create_server", lambda settings: InterruptedServer())
    assert cli.run([]) == cli.EXIT_INTERRUPTED
    assert capsys.readouterr().out == ""


@pytest.mark.usefixtures("restore_logging")
def test_configure_logging_targets_stderr_and_quiets_http_loggers(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("DEBUG")
    root = logging.getLogger()
    assert len(root.handlers) == 1
    assert root.level == logging.DEBUG
    for name in ("httpx2", "httpcore2"):
        assert logging.getLogger(name).level == logging.WARNING
    logging.getLogger("inventree_mcp.test").info("hello stderr")
    logging.getLogger("httpx2").info("GET https://host/api/part/?search=secret")
    out, err = capsys.readouterr()
    assert out == ""
    assert "hello stderr" in err
    assert "search=secret" not in err


@pytest.mark.usefixtures("restore_logging")
def test_configure_logging_replaces_existing_handlers() -> None:
    root = logging.getLogger()
    root.addHandler(logging.NullHandler())
    configure_logging("WARNING")
    assert len(root.handlers) == 1
    assert root.level == logging.WARNING


def test_version_option(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        cli.run(["--version"])
    assert info.value.code == 0
    assert capsys.readouterr().out.startswith("inventree-mcp ")
