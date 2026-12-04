"""Structured audit events for write operations: one JSON line per event on stderr.

Recorded: time, event, operation, plan id and digest, step, endpoint template, object ids,
changed field *names* and the outcome. Never recorded: credentials, tokens, field values or
upstream message text. This is ordinary logging: it is neither tamper-resistant nor durable
beyond however stderr is collected.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

__all__ = ["audit"]

_logger = logging.getLogger("inventree_mcp.audit")
_ALLOWED = frozenset(
    {
        "operation",
        "plan_id",
        "digest",
        "step",
        "steps",
        "endpoint",
        "part_id",
        "template_id",
        "parameter_id",
        "object_id",
        "list_id",
        "fields",
        "outcome",
        "http_status",
        "approval",
        "reason",
    }
)


def audit(event: str, **fields: object) -> None:
    unexpected = set(fields) - _ALLOWED
    if unexpected:  # programming error: never log an unvetted field
        raise ValueError(f"unvetted audit field(s): {sorted(unexpected)}")
    record: dict[str, object] = {
        "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "event": event,
    }
    record.update(fields)
    _logger.info("AUDIT %s", json.dumps(record, sort_keys=True, default=str))
