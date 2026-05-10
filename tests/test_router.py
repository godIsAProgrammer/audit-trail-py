"""HTTP-level tests for audit_trail.router."""
from __future__ import annotations

import io
import json
import unittest
from typing import Any
from urllib.parse import quote

from audit_trail.router import AuditRouter
from audit_trail.store import create_default_store


class _Headers:
    def __init__(self, length: int) -> None:
        self._headers = {"content-length": str(length)}

    def get(self, key: str, default: str = "") -> str:
        return self._headers.get(key.lower(), default)


class _StubHandler:
    def __init__(self, method: str, path: str, body: bytes = b"") -> None:
        self.command = method
        self.path = path
        self.headers = _Headers(len(body))
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status: int = 0
        self._headers_sent: dict[str, str] = {}

    def send_response(self, status: int) -> None:
        self.status = status

    def send_header(self, key: str, value: str) -> None:
        self._headers_sent[key.lower()] = value

    def end_headers(self) -> None:
        return

    def json_body(self) -> Any:
        raw = self.wfile.getvalue()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))


def _default_router() -> AuditRouter:
    return AuditRouter(create_default_store())


def _call(method: str, path: str, body: dict | None = None) -> _StubHandler:
    payload = b"" if body is None else json.dumps(body).encode("utf-8")
    handler = _StubHandler(method, path, payload)
    _default_router().handle(handler)
    return handler


class HealthAndMetricsTests(unittest.TestCase):
    def test_health_returns_ok(self) -> None:
        handler = _call("GET", "/health")
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.json_body(), {"ok": True})

    def test_metrics_returns_default_counts(self) -> None:
        handler = _call("GET", "/metrics")
        self.assertEqual(handler.status, 200)
        body = handler.json_body()
        self.assertEqual(body["total_events"], 3)
        self.assertEqual(body["distinct_actors"], 2)
        self.assertEqual(body["distinct_targets"], 1)


class ListEventsTests(unittest.TestCase):
    def test_list_default_returns_three(self) -> None:
        handler = _call("GET", "/events")
        body = handler.json_body()
        self.assertEqual(handler.status, 200)
        self.assertEqual(body["count"], 3)
        self.assertEqual(body["events"][0]["action"], "role.assign")

    def test_list_filter_by_actor(self) -> None:
        handler = _call("GET", "/events?actor_id=u_alice")
        body = handler.json_body()
        self.assertEqual(body["count"], 2)

    def test_list_filter_by_action(self) -> None:
        handler = _call("GET", "/events?action=role.assign")
        body = handler.json_body()
        self.assertEqual(body["count"], 1)

    def test_list_invalid_limit(self) -> None:
        handler = _call("GET", "/events?limit=0")
        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.json_body()["code"], "invalid_limit")

    def test_list_invalid_since(self) -> None:
        handler = _call("GET", "/events?since=yesterday")
        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.json_body()["code"], "invalid_since")


class CreateEventTests(unittest.TestCase):
    def setUp(self) -> None:
        self.router = AuditRouter(create_default_store())

    def _post(self, body: dict | None) -> _StubHandler:
        payload = b"" if body is None else json.dumps(body).encode("utf-8")
        handler = _StubHandler("POST", "/events", payload)
        self.router.handle(handler)
        return handler

    def test_create_event_returns_201(self) -> None:
        handler = self._post(
            {
                "actor_id": "u_carol",
                "action": "post.publish",
                "target": "post:99",
                "occurred_at": "2026-05-10T08:00:00Z",
            }
        )
        self.assertEqual(handler.status, 201)
        self.assertIn("event", handler.json_body())

    def test_create_event_invalid_actor(self) -> None:
        handler = self._post(
            {
                "actor_id": "carol",
                "action": "post.publish",
                "target": "post:99",
                "occurred_at": "2026-05-10T08:00:00Z",
            }
        )
        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.json_body()["code"], "invalid_actor_id")

    def test_create_event_missing_body(self) -> None:
        handler = self._post(None)
        self.assertEqual(handler.status, 400)


class BulkRouteTests(unittest.TestCase):
    def test_bulk_partial_success(self) -> None:
        body = {
            "events": [
                {
                    "actor_id": "u_alice",
                    "action": "user.delete",
                    "target": "user:99",
                    "occurred_at": "2026-05-10T09:00:00Z",
                },
                {
                    "actor_id": "BAD",
                    "action": "user.delete",
                    "target": "user:100",
                    "occurred_at": "2026-05-10T09:01:00Z",
                },
            ]
        }
        handler = _call("POST", "/events/bulk", body)
        self.assertEqual(handler.status, 200)
        results = handler.json_body()["results"]
        self.assertIn("event", results[0])
        self.assertEqual(results[1]["code"], "invalid_actor_id")

    def test_bulk_missing_events_key(self) -> None:
        handler = _call("POST", "/events/bulk", {"items": []})
        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.json_body()["code"], "invalid_bulk")


class GetEventTests(unittest.TestCase):
    def test_get_event_not_found(self) -> None:
        handler = _call("GET", "/events/evt_19990101000000_zzzzzz")
        self.assertEqual(handler.status, 404)
        self.assertEqual(handler.json_body()["code"], "event_not_found")


class TimelineAndHistoryTests(unittest.TestCase):
    def test_actor_timeline(self) -> None:
        handler = _call("GET", "/actors/u_alice/timeline")
        body = handler.json_body()
        self.assertEqual(handler.status, 200)
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["actor_id"], "u_alice")

    def test_actor_timeline_unknown(self) -> None:
        handler = _call("GET", "/actors/u_nobody/timeline")
        self.assertEqual(handler.status, 404)
        self.assertEqual(handler.json_body()["code"], "actor_not_found")

    def test_target_history_url_decode(self) -> None:
        handler = _call("GET", f"/targets/{quote('user:42', safe='')}/history")
        body = handler.json_body()
        self.assertEqual(handler.status, 200)
        self.assertEqual(body["target"], "user:42")
        self.assertEqual(body["count"], 3)


class ErrorRoutingTests(unittest.TestCase):
    def test_unknown_route(self) -> None:
        handler = _call("GET", "/whatever")
        self.assertEqual(handler.status, 404)
        self.assertEqual(handler.json_body()["code"], "route_not_found")

    def test_method_not_allowed(self) -> None:
        handler = _call("PUT", "/events")
        self.assertEqual(handler.status, 405)
        self.assertEqual(handler.json_body()["code"], "method_not_allowed")

    def test_invalid_json(self) -> None:
        handler = _StubHandler("POST", "/events", b"{not json")
        _default_router().handle(handler)
        self.assertEqual(handler.status, 400)
        self.assertEqual(handler.json_body()["code"], "invalid_json")


if __name__ == "__main__":
    unittest.main()
