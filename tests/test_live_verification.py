"""The live-verification script, exercised against the synthetic inventory."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import httpx2
import pytest

from inventree_mcp.config import Settings

from .part_fixtures import MockInventory

MakeSettings = Callable[..., Settings]
pytestmark = pytest.mark.anyio
SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "live_verification.py"
# Inventory text from the fixtures that must never appear in the sanitised summary.
FORBIDDEN = (
    "Electronics",
    "Passives",
    "Ceramic",
    "Resistors",
    "RC0402",
    "Package",
    "X7R",
    "Workshop",
)


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("live_verification", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["live_verification"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def script() -> ModuleType:
    return load_script()


async def run(script: ModuleType, settings: Settings, **kwargs: object) -> object:
    mock = MockInventory()
    return await script.verify(settings, inner=httpx2.MockTransport(mock.handler), **kwargs)


async def test_categories_session_passes_within_the_cap(
    script: ModuleType, make_settings: MakeSettings
) -> None:
    report = await run(script, make_settings())
    lines = report.lines()  # type: ignore[attr-defined]
    text = "\n".join(lines)
    assert report.passed  # type: ignore[attr-defined]
    assert report.requests_sent <= 20  # type: ignore[attr-defined]
    assert "inheritance: exercised" in text  # the deepest category inherits assignments
    assert [line.split()[1].rstrip(":") for line in lines if line.strip().startswith("PASS")] == [
        "get_server_info",
        "list_categories",
        "get_category",
        "get_category_parameters",
        "list_parameter_templates",
    ]
    assert not any(word in text for word in FORBIDDEN)


async def test_category_without_inheritance_is_reported_as_untested(
    script: ModuleType, make_settings: MakeSettings
) -> None:
    report = await run(script, make_settings(), category_id=9)
    text = "\n".join(report.lines())  # type: ignore[attr-defined]
    assert "inheritance: NOT TESTED" in text
    assert "category: provided by the operator" in text


async def test_cap_stops_the_session_without_sending_more(
    script: ModuleType, make_settings: MakeSettings
) -> None:
    report = await run(script, make_settings(), cap=4)
    assert report.requests_sent == 4  # type: ignore[attr-defined]
    assert report.cap_reached  # type: ignore[attr-defined]
    assert not report.passed  # type: ignore[attr-defined]
    assert "STOP" in "\n".join(report.lines())  # type: ignore[attr-defined]


async def test_parts_session_passes_within_the_cap(
    script: ModuleType, make_settings: MakeSettings
) -> None:
    report = await run(script, make_settings(), group="parts")
    text = "\n".join(report.lines())  # type: ignore[attr-defined]
    assert report.passed, text  # type: ignore[attr-defined]
    assert report.requests_sent <= 20  # type: ignore[attr-defined]
    assert not any(word in text for word in FORBIDDEN)


async def test_incompatible_api_fails_cleanly(
    script: ModuleType, make_settings: MakeSettings
) -> None:
    from .inventree_fixtures import info_payload

    mock = MockInventory(payload_override={"/api/": info_payload(apiVersion=571)})
    report = await script.verify(make_settings(), inner=httpx2.MockTransport(mock.handler))
    assert not report.passed
    assert "ordinary_operations_allowed=False" in "\n".join(report.lines())


def test_cli_rejects_missing_env_file(script: ModuleType, tmp_path: Path) -> None:
    assert script.main(["--env-file", str(tmp_path / "absent.env")]) == 3
