"""API compatibility policy for the InvenTree diagnostic."""

from decimal import Decimal
from typing import Any

import pytest

from inventree_mcp.access import CompatibilityStatus, CompatibilityVerdict, evaluate_compatibility
from inventree_mcp.models import parse_server_info

from .inventree_fixtures import info_payload


def compat(**changes: Any) -> CompatibilityVerdict:
    return evaluate_compatibility(parse_server_info(info_payload(**changes)))


def without(payload: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: value for name, value in payload.items() if name != key}


def test_api_570_is_verified() -> None:
    verdict = compat()
    assert verdict.status is CompatibilityStatus.VERIFIED
    assert verdict.verified
    assert (verdict.api_version, verdict.server_version) == (570, "1.7.4")
    assert verdict.reasons == ()


@pytest.mark.parametrize("api", [1, 450, 569])
def test_older_api_version_is_unsupported(api: int) -> None:
    verdict = compat(apiVersion=api)
    assert verdict.status is CompatibilityStatus.UNSUPPORTED_OLDER
    assert not verdict.verified


@pytest.mark.parametrize("api", [571, 600, 99_999])
def test_newer_api_version_is_untested_and_diagnostics_only(api: int) -> None:
    verdict = compat(apiVersion=api, version="1.8.0")
    assert verdict.status is CompatibilityStatus.NEWER_UNTESTED
    assert not verdict.verified
    assert verdict.warnings
    assert verdict.reasons


def test_missing_api_version_is_unknown() -> None:
    verdict = evaluate_compatibility(parse_server_info(without(info_payload(), "apiVersion")))
    assert verdict.status is CompatibilityStatus.UNKNOWN


def test_null_api_version_is_unknown() -> None:
    assert compat(apiVersion=None).status is CompatibilityStatus.UNKNOWN


@pytest.mark.parametrize("api", ["570", True, False, Decimal("570"), Decimal("570.0"), [570]])
def test_api_version_of_wrong_type_is_invalid(api: Any) -> None:
    assert compat(apiVersion=api).status is CompatibilityStatus.INVALID


@pytest.mark.parametrize("api", [0, -570, 100_001, 10**12])
def test_implausible_api_version_is_invalid(api: int) -> None:
    assert compat(apiVersion=api).status is CompatibilityStatus.INVALID


@pytest.mark.parametrize(
    "version", [None, "", "1.7", "v1.7.4", "1.7.4\n", "1.7.4; drop", 174, "1.7.4 " + "x" * 40]
)
def test_malformed_server_version_is_invalid(version: Any) -> None:
    assert compat(version=version).status is CompatibilityStatus.INVALID


def test_missing_server_version_is_invalid() -> None:
    verdict = evaluate_compatibility(parse_server_info(without(info_payload(), "version")))
    assert verdict.status is CompatibilityStatus.INVALID


@pytest.mark.parametrize("version", ["1.7.4", "1.7.5", "1.8.0 dev", "2.0.0-rc1"])
def test_wellformed_server_versions(version: str) -> None:
    assert compat(version=version).status is CompatibilityStatus.VERIFIED


@pytest.mark.parametrize("server", ["NotInvenTree", None, "inventree", 1])
def test_non_inventree_server_is_invalid(server: Any) -> None:
    assert compat(server=server).status is CompatibilityStatus.INVALID


@pytest.mark.parametrize("payload", [[], "x", None, 570])
def test_non_object_info_is_invalid(payload: Any) -> None:
    assert evaluate_compatibility(parse_server_info(payload)).status is (
        CompatibilityStatus.INVALID
    )


def test_additional_harmless_info_fields_are_ignored() -> None:
    verdict = compat(new_field={"nested": [1, 2]}, another="value")
    assert verdict.status is CompatibilityStatus.VERIFIED


def test_api_version_is_distinguished_from_release_version() -> None:
    # A release string that looks like a large number must not be read as an API version.
    assert compat(apiVersion=None, version="570.0.0").status is CompatibilityStatus.UNKNOWN
