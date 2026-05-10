"""In-memory audit event store with secondary indexes and validation."""
from __future__ import annotations

import json
import re
import secrets
from bisect import insort
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

ACTOR_ID_PATTERN = re.compile(r"^u_[a-z0-9_]{2,40}$")
ACTION_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,31}$")
EVENT_ID_PATTERN = re.compile(r"^evt_\d{14}_[A-Za-z0-9]{6}$")
IPV4_PATTERN = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")

MAX_TARGET_LEN = 200
MAX_METADATA_BYTES = 4096
MAX_BULK = 200
MAX_LIMIT = 500
DEFAULT_LIMIT = 50


class AuditError(Exception):
    code = "audit_error"

    def __init__(self, message: str, code: Optional[str] = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class ValidationError(AuditError):
    code = "invalid_event"


class NotFoundError(AuditError):
    code = "event_not_found"


class ConflictError(AuditError):
    code = "duplicate_event_id"


@dataclass
class Event:
    id: str
    actor_id: str
    action: str
    target: str
    metadata: dict[str, Any]
    ip: Optional[str]
    occurred_at: datetime
    recorded_at: datetime

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "actor_id": self.actor_id,
            "action": self.action,
            "target": self.target,
            "metadata": self.metadata,
            "ip": self.ip,
            "occurred_at": _iso(self.occurred_at),
            "recorded_at": _iso(self.recorded_at),
        }


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def parse_iso(raw: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("empty")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _validate_actor_id(value: Any) -> str:
    if not isinstance(value, str) or not ACTOR_ID_PATTERN.fullmatch(value):
        raise ValidationError("actor_id must match ^u_[a-z0-9_]{2,40}$", "invalid_actor_id")
    return value


def _validate_action(value: Any) -> str:
    if not isinstance(value, str) or not ACTION_PATTERN.fullmatch(value):
        raise ValidationError(
            "action must match <namespace>.<verb>, lowercase",
            "invalid_action",
        )
    return value


def _validate_target(value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError("target must be string", "invalid_target")
    text = value.strip()
    if not text or len(text) > MAX_TARGET_LEN:
        raise ValidationError(
            f"target length must be 1..{MAX_TARGET_LEN}", "invalid_target",
        )
    return text


def _validate_metadata(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError("metadata must be object", "invalid_metadata")
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"metadata not JSON-serializable: {exc}", "invalid_metadata")
    if len(encoded.encode("utf-8")) > MAX_METADATA_BYTES:
        raise ValidationError(
            f"metadata serialized must be <= {MAX_METADATA_BYTES} bytes",
            "metadata_too_large",
        )
    return value


def _validate_ip(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not IPV4_PATTERN.fullmatch(value):
        raise ValidationError("ip must be IPv4 dotted-quad string", "invalid_ip")
    parts = value.split(".")
    if any(int(p) > 255 for p in parts):
        raise ValidationError("ip octet out of range", "invalid_ip")
    return value


def _validate_occurred_at(value: Any) -> datetime:
    if value is None or value == "":
        raise ValidationError("occurred_at required", "invalid_occurred_at")
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str):
        raise ValidationError("occurred_at must be ISO 8601 string", "invalid_occurred_at")
    try:
        return parse_iso(value)
    except ValueError:
        raise ValidationError("occurred_at not ISO 8601", "invalid_occurred_at")


def _generate_event_id(now_fn: Callable[[], datetime]) -> str:
    now = now_fn()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S")
    suffix = secrets.token_urlsafe(6)[:6].replace("-", "x").replace("_", "y")
    if len(suffix) < 6:
        suffix = (suffix + "abcdef")[:6]
    return f"evt_{stamp}_{suffix}"


@dataclass
class AuditStore:
    now_fn: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))
    _events: dict[str, Event] = field(default_factory=dict)
    _by_actor: dict[str, list[str]] = field(default_factory=dict)
    _by_target: dict[str, list[str]] = field(default_factory=dict)
    _action_counts: Counter = field(default_factory=Counter)
    _sorted_recorded: list[tuple[datetime, str]] = field(default_factory=list)

    def create_event(self, payload: dict[str, Any]) -> Event:
        if not isinstance(payload, dict):
            raise ValidationError("payload must be object", "invalid_event")

        actor_id = _validate_actor_id(payload.get("actor_id"))
        action = _validate_action(payload.get("action"))
        target = _validate_target(payload.get("target"))
        metadata = _validate_metadata(payload.get("metadata"))
        ip = _validate_ip(payload.get("ip"))
        occurred_at = _validate_occurred_at(payload.get("occurred_at"))

        recorded_at = self.now_fn()
        if recorded_at.tzinfo is None:
            recorded_at = recorded_at.replace(tzinfo=timezone.utc)

        provided_id = payload.get("id")
        if provided_id is not None:
            if not isinstance(provided_id, str) or not EVENT_ID_PATTERN.fullmatch(provided_id):
                raise ValidationError(
                    "id must match ^evt_\\d{14}_[A-Za-z0-9]{6}$", "invalid_event_id",
                )
            if provided_id in self._events:
                raise ConflictError("event id already exists")
            event_id = provided_id
        else:
            event_id = _generate_event_id(self.now_fn)
            while event_id in self._events:
                event_id = _generate_event_id(self.now_fn)

        event = Event(
            id=event_id,
            actor_id=actor_id,
            action=action,
            target=target,
            metadata=metadata,
            ip=ip,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
        )
        self._index(event)
        return event

    def _index(self, event: Event) -> None:
        self._events[event.id] = event
        self._by_actor.setdefault(event.actor_id, []).append(event.id)
        self._by_target.setdefault(event.target, []).append(event.id)
        self._action_counts[event.action] += 1
        insort(self._sorted_recorded, (event.recorded_at, event.id))

    def bulk_create(self, payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(payloads, list):
            raise ValidationError("events must be array", "invalid_bulk")
        if not payloads:
            raise ValidationError("events must have at least 1 entry", "invalid_bulk")
        if len(payloads) > MAX_BULK:
            raise ValidationError(
                f"events length must be <= {MAX_BULK}", "too_many_events",
            )
        results: list[dict[str, Any]] = []
        for payload in payloads:
            try:
                event = self.create_event(payload)
                results.append({"event": event.to_public()})
            except AuditError as exc:
                results.append({"error": str(exc), "code": exc.code})
        return results

    def get_event(self, event_id: str) -> Event:
        event = self._events.get(event_id)
        if event is None:
            raise NotFoundError(f"event {event_id} not found")
        return event

    def list_events(
        self,
        actor_id: Optional[str] = None,
        action: Optional[str] = None,
        target: Optional[str] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        limit: int = DEFAULT_LIMIT,
    ) -> list[Event]:
        if not isinstance(limit, int) or limit <= 0 or limit > MAX_LIMIT:
            raise ValidationError(
                f"limit must be in 1..{MAX_LIMIT}", "invalid_limit",
            )

        candidates: Iterable[Event]
        if actor_id is not None:
            ids = self._by_actor.get(actor_id, [])
            candidates = (self._events[i] for i in ids)
        elif target is not None:
            ids = self._by_target.get(target, [])
            candidates = (self._events[i] for i in ids)
        else:
            candidates = self._events.values()

        results: list[Event] = []
        for event in candidates:
            if action is not None and event.action != action:
                continue
            if target is not None and actor_id is not None and event.target != target:
                continue
            if since is not None and event.occurred_at < since:
                continue
            if until is not None and event.occurred_at > until:
                continue
            results.append(event)

        results.sort(key=lambda e: (e.occurred_at, e.id), reverse=True)
        return results[:limit]

    def actor_timeline(self, actor_id: str, limit: int = DEFAULT_LIMIT) -> list[Event]:
        if not ACTOR_ID_PATTERN.fullmatch(actor_id or ""):
            raise ValidationError("actor_id pattern mismatch", "invalid_actor_id")
        if actor_id not in self._by_actor:
            raise NotFoundError(f"actor {actor_id} has no events", "actor_not_found")
        return self.list_events(actor_id=actor_id, limit=limit)

    def target_history(self, target: str, limit: int = DEFAULT_LIMIT) -> list[Event]:
        target = _validate_target(target)
        if target not in self._by_target:
            raise NotFoundError(f"target {target} has no events", "target_not_found")
        return self.list_events(target=target, limit=limit)

    def metrics(self) -> dict[str, Any]:
        last_recorded_at = self._sorted_recorded[-1][0] if self._sorted_recorded else None
        return {
            "total_events": len(self._events),
            "distinct_actors": len(self._by_actor),
            "distinct_actions": len(self._action_counts),
            "distinct_targets": len(self._by_target),
            "actions": dict(self._action_counts),
            "last_recorded_at": _iso(last_recorded_at) if last_recorded_at else None,
        }


def create_default_store(now_fn: Optional[Callable[[], datetime]] = None) -> AuditStore:
    if now_fn is None:
        counter = {"i": 0}
        base = datetime(2026, 5, 9, 10, 0, 0, tzinfo=timezone.utc)

        def _next() -> datetime:
            counter["i"] += 1
            return base.replace(second=counter["i"])

        now_fn = _next

    store = AuditStore(now_fn=now_fn)
    store.create_event(
        {
            "actor_id": "u_alice",
            "action": "user.create",
            "target": "user:42",
            "metadata": {"role": "viewer"},
            "ip": "10.0.0.1",
            "occurred_at": "2026-05-09T10:00:00Z",
        }
    )
    store.create_event(
        {
            "actor_id": "u_alice",
            "action": "user.update",
            "target": "user:42",
            "metadata": {"changed": ["email"]},
            "ip": "10.0.0.1",
            "occurred_at": "2026-05-09T10:05:00Z",
        }
    )
    store.create_event(
        {
            "actor_id": "u_bob",
            "action": "role.assign",
            "target": "user:42",
            "metadata": {"role": "admin", "by": "u_bob"},
            "ip": "10.0.0.2",
            "occurred_at": "2026-05-09T10:10:00Z",
        }
    )
    return store
