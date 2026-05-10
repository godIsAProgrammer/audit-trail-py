"""HTTP routing for audit trail service."""
from __future__ import annotations

import json
import re
from http import HTTPStatus
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

from audit_trail.store import (
    AuditError,
    AuditStore,
    ConflictError,
    DEFAULT_LIMIT,
    MAX_BULK,
    MAX_LIMIT,
    NotFoundError,
    ValidationError,
    parse_iso,
)


_ACTOR_TIMELINE = re.compile(r"^/actors/(?P<actor_id>[^/]+)/timeline$")
_TARGET_HISTORY = re.compile(r"^/targets/(?P<target>[^/]+)/history$")
_EVENT_BY_ID = re.compile(r"^/events/(?P<event_id>[^/]+)$")


class AuditRouter:
    def __init__(self, store: AuditStore) -> None:
        self.store = store

    def handle(self, handler) -> None:
        try:
            parsed = urlparse(handler.path)
            path = parsed.path
            query = parse_qs(parsed.query, keep_blank_values=True)
            method = handler.command

            if path == "/health" and method == "GET":
                return self._respond(handler, HTTPStatus.OK, {"ok": True})

            if path == "/metrics" and method == "GET":
                return self._respond(handler, HTTPStatus.OK, self.store.metrics())

            if path == "/events":
                if method == "GET":
                    return self._list_events(handler, query)
                if method == "POST":
                    return self._create_event(handler)
                return self._method_not_allowed(handler)

            if path == "/events/bulk" and method == "POST":
                return self._bulk_create(handler)

            m = _EVENT_BY_ID.fullmatch(path)
            if m and path != "/events/bulk":
                if method == "GET":
                    return self._get_event(handler, m.group("event_id"))
                return self._method_not_allowed(handler)

            m = _ACTOR_TIMELINE.fullmatch(path)
            if m:
                if method == "GET":
                    return self._actor_timeline(handler, unquote(m.group("actor_id")), query)
                return self._method_not_allowed(handler)

            m = _TARGET_HISTORY.fullmatch(path)
            if m:
                if method == "GET":
                    return self._target_history(handler, unquote(m.group("target")), query)
                return self._method_not_allowed(handler)

            return self._respond(
                handler,
                HTTPStatus.NOT_FOUND,
                {"error": "route not found", "code": "route_not_found"},
            )
        except AuditError as exc:
            self._error(handler, exc)
        except json.JSONDecodeError as exc:
            self._respond(
                handler,
                HTTPStatus.BAD_REQUEST,
                {"error": f"invalid JSON: {exc.msg}", "code": "invalid_json"},
            )
        except Exception as exc:  # pragma: no cover - last-resort guard
            self._respond(
                handler,
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": str(exc), "code": "internal_error"},
            )

    def _list_events(self, handler, query: dict[str, list[str]]) -> None:
        actor_id = _first(query, "actor_id")
        action = _first(query, "action")
        target = _first(query, "target")
        since_raw = _first(query, "since")
        until_raw = _first(query, "until")
        limit_raw = _first(query, "limit")

        since = _parse_dt_query(since_raw, "invalid_since") if since_raw else None
        until = _parse_dt_query(until_raw, "invalid_until") if until_raw else None
        limit = _parse_limit(limit_raw)

        events = self.store.list_events(
            actor_id=actor_id,
            action=action,
            target=target,
            since=since,
            until=until,
            limit=limit,
        )
        self._respond(
            handler,
            HTTPStatus.OK,
            {"events": [e.to_public() for e in events], "count": len(events)},
        )

    def _create_event(self, handler) -> None:
        payload = self._read_json(handler)
        event = self.store.create_event(payload)
        self._respond(handler, HTTPStatus.CREATED, {"event": event.to_public()})

    def _bulk_create(self, handler) -> None:
        payload = self._read_json(handler)
        if not isinstance(payload, dict) or "events" not in payload:
            raise ValidationError("body must include 'events' array", "invalid_bulk")
        results = self.store.bulk_create(payload["events"])
        self._respond(handler, HTTPStatus.OK, {"results": results, "count": len(results)})

    def _get_event(self, handler, event_id: str) -> None:
        event = self.store.get_event(event_id)
        self._respond(handler, HTTPStatus.OK, {"event": event.to_public()})

    def _actor_timeline(self, handler, actor_id: str, query: dict[str, list[str]]) -> None:
        limit = _parse_limit(_first(query, "limit"))
        events = self.store.actor_timeline(actor_id, limit=limit)
        self._respond(
            handler,
            HTTPStatus.OK,
            {"actor_id": actor_id, "events": [e.to_public() for e in events], "count": len(events)},
        )

    def _target_history(self, handler, target: str, query: dict[str, list[str]]) -> None:
        limit = _parse_limit(_first(query, "limit"))
        events = self.store.target_history(target, limit=limit)
        self._respond(
            handler,
            HTTPStatus.OK,
            {"target": target, "events": [e.to_public() for e in events], "count": len(events)},
        )

    def _method_not_allowed(self, handler) -> None:
        self._respond(
            handler,
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"error": f"method {handler.command} not allowed", "code": "method_not_allowed"},
        )

    def _read_json(self, handler) -> Any:
        length = int(handler.headers.get("content-length", "0") or 0)
        if length <= 0:
            raise ValidationError("body required", "invalid_event")
        raw = handler.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _respond(self, handler, status: HTTPStatus, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        handler.send_response(int(status))
        handler.send_header("content-type", "application/json; charset=utf-8")
        handler.send_header("content-length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def _error(self, handler, exc: AuditError) -> None:
        if isinstance(exc, NotFoundError):
            status = HTTPStatus.NOT_FOUND
        elif isinstance(exc, ConflictError):
            status = HTTPStatus.CONFLICT
        elif isinstance(exc, ValidationError):
            status = HTTPStatus.BAD_REQUEST
        else:
            status = HTTPStatus.BAD_REQUEST
        self._respond(handler, status, {"error": str(exc), "code": exc.code})


def _first(query: dict[str, list[str]], key: str) -> Optional[str]:
    values = query.get(key)
    if not values:
        return None
    value = values[0]
    if value == "":
        return None
    return value


def _parse_dt_query(raw: str, code: str) -> Any:
    try:
        return parse_iso(raw)
    except ValueError:
        raise ValidationError(f"{code} must be ISO 8601", code)


def _parse_limit(raw: Optional[str]) -> int:
    if raw is None:
        return DEFAULT_LIMIT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValidationError(f"limit must be 1..{MAX_LIMIT}", "invalid_limit")
    if value <= 0 or value > MAX_LIMIT:
        raise ValidationError(f"limit must be 1..{MAX_LIMIT}", "invalid_limit")
    return value
