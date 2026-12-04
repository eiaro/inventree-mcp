"""Synthetic InvenTree API version diagnostics. All values are invented."""

from __future__ import annotations

import json
from typing import Any


def info_payload(**overrides: Any) -> dict[str, Any]:
    """``GET /api/`` for a non-staff user at InvenTree 1.7.4 / API 570."""
    payload: dict[str, Any] = {
        "server": "InvenTree",
        "id": "synthetic-instance-id",
        "version": "1.7.4",
        "instance": "Synthetic Test Instance",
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
    payload.update(overrides)
    return payload


def encode(payload: Any) -> bytes:
    return json.dumps(payload).encode("utf-8")
