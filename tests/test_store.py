"""Domain tests for audit_trail.store."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from audit_trail.store import (
    ACTION_PATTERN,
    ACTOR_ID_PATTERN,
    AuditStore,
    ConflictError,
    DEFAULT_LIMIT,
    EVENT_ID_PATTERN,
    Event,
    MAX_BULK,
    MAX_LIMIT,
    MAX_METADATA_BYTES,
    MAX_TARGET_LEN,
    NotFoundError,
    ValidationError,
    create_default_store,
    parse_iso,
)


def _store(seconds: int = 0) -> AuditStore:
    counter = {"i": seconds}
    base = datetime(2026, 5, 9, 12, 0, 0, tzinfo=timezone.utc)

    def _next() -> datetime:
        counter["i"] += 1
        return base.replace(second=counter["i"] % 60, minute=12 + counter["i"] // 60)

    return AuditStore(now_fn=_next)


class EventIdTests(unittest.TestCase):
    def test_default_store_event_ids_match_pattern(self) -> None:
        store = create_default_store()
        ids = list(store._events.keys())
        self.assertEqual(len(ids), 3)
        for event_id in ids:
            self.assertRegex(event_id, EVENT_ID_PATTERN)

    def test_event_ids_unique_under_collision(self) -> None:
        store = _store()
        seen = set()
        for _ in range(50):
            event = store.create_event(
                {
                    "actor_id": "u_loadtester",
                    "action": "load.tick",
                    "target": "queue:main",
                    "occurred_at": "2026-05-09T12:00:00Z",
                }
            )
            self.assertNotIn(event.id, seen)
            seen.add(event.id)


class ValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = _store()
        self.base_payload = {
            "actor_id": "u_alice",
            "action": "user.create",
            "target": "user:42",
            "metadata": {"role": "viewer"},
            "ip": "10.0.0.1",
            "occurred_at": "2026-05-09T10:00:00Z",
        }

    def test_actor_id_pattern_rejects_uppercase(self) -> None:
        payload = {**self.base_payload, "actor_id": "u_Alice"}
        with self.assertRaises(ValidationError) as ctx:
            self.store.create_event(payload)
        self.assertEqual(ctx.exception.code, "invalid_actor_id")

    def test_action_must_be_namespaced(self) -> None:
        payload = {**self.base_payload, "action": "create"}
        with self.assertRaises(ValidationError) as ctx:
            self.store.create_event(payload)
        self.assertEqual(ctx.exception.code, "invalid_action")

    def test_target_length_upper_bound(self) -> None:
        payload = {**self.base_payload, "target": "x" * (MAX_TARGET_LEN + 1)}
        with self.assertRaises(ValidationError) as ctx:
            self.store.create_event(payload)
        self.assertEqual(ctx.exception.code, "invalid_target")

    def test_metadata_size_cap(self) -> None:
        payload = {**self.base_payload, "metadata": {"blob": "y" * (MAX_METADATA_BYTES + 1)}}
        with self.assertRaises(ValidationError) as ctx:
            self.store.create_event(payload)
        self.assertEqual(ctx.exception.code, "metadata_too_large")

    def test_metadata_must_be_object(self) -> None:
        payload = {**self.base_payload, "metadata": [1, 2]}
        with self.assertRaises(ValidationError) as ctx:
            self.store.create_event(payload)
        self.assertEqual(ctx.exception.code, "invalid_metadata")

    def test_ip_must_be_dotted_quad(self) -> None:
        payload = {**self.base_payload, "ip": "999.0.0.1"}
        with self.assertRaises(ValidationError) as ctx:
            self.store.create_event(payload)
        self.assertEqual(ctx.exception.code, "invalid_ip")

    def test_occurred_at_required(self) -> None:
        payload = {**self.base_payload}
        payload.pop("occurred_at")
        with self.assertRaises(ValidationError) as ctx:
            self.store.create_event(payload)
        self.assertEqual(ctx.exception.code, "invalid_occurred_at")

    def test_occurred_at_must_be_iso(self) -> None:
        payload = {**self.base_payload, "occurred_at": "2026/05/09 10:00"}
        with self.assertRaises(ValidationError) as ctx:
            self.store.create_event(payload)
        self.assertEqual(ctx.exception.code, "invalid_occurred_at")


class CreateAndIndexTests(unittest.TestCase):
    def test_create_returns_event_with_recorded_at(self) -> None:
        store = _store()
        event = store.create_event(
            {
                "actor_id": "u_alice",
                "action": "user.create",
                "target": "user:42",
                "occurred_at": "2026-05-09T10:00:00Z",
            }
        )
        self.assertIsInstance(event, Event)
        self.assertIsNotNone(event.recorded_at)
        self.assertGreaterEqual(event.recorded_at, event.occurred_at)

    def test_duplicate_provided_id_raises_conflict(self) -> None:
        store = _store()
        store.create_event(
            {
                "id": "evt_20260509120000_aaaaaa",
                "actor_id": "u_alice",
                "action": "user.create",
                "target": "user:42",
                "occurred_at": "2026-05-09T10:00:00Z",
            }
        )
        with self.assertRaises(ConflictError):
            store.create_event(
                {
                    "id": "evt_20260509120000_aaaaaa",
                    "actor_id": "u_alice",
                    "action": "user.create",
                    "target": "user:42",
                    "occurred_at": "2026-05-09T10:00:00Z",
                }
            )

    def test_provided_id_must_match_pattern(self) -> None:
        store = _store()
        with self.assertRaises(ValidationError) as ctx:
            store.create_event(
                {
                    "id": "wrong_id",
                    "actor_id": "u_alice",
                    "action": "user.create",
                    "target": "user:42",
                    "occurred_at": "2026-05-09T10:00:00Z",
                }
            )
        self.assertEqual(ctx.exception.code, "invalid_event_id")

    def test_secondary_indexes_populated(self) -> None:
        store = create_default_store()
        self.assertIn("u_alice", store._by_actor)
        self.assertEqual(len(store._by_actor["u_alice"]), 2)
        self.assertEqual(len(store._by_target["user:42"]), 3)
        self.assertEqual(store._action_counts["user.update"], 1)


class BulkTests(unittest.TestCase):
    def test_bulk_partial_success(self) -> None:
        store = _store()
        results = store.bulk_create(
            [
                {
                    "actor_id": "u_alice",
                    "action": "user.create",
                    "target": "user:42",
                    "occurred_at": "2026-05-09T10:00:00Z",
                },
                {
                    "actor_id": "BAD",
                    "action": "user.create",
                    "target": "user:43",
                    "occurred_at": "2026-05-09T10:01:00Z",
                },
                {
                    "actor_id": "u_bob",
                    "action": "user.delete",
                    "target": "user:44",
                    "occurred_at": "2026-05-09T10:02:00Z",
                },
            ]
        )
        self.assertEqual(len(results), 3)
        self.assertIn("event", results[0])
        self.assertEqual(results[1]["code"], "invalid_actor_id")
        self.assertIn("event", results[2])

    def test_bulk_too_many_events(self) -> None:
        store = _store()
        with self.assertRaises(ValidationError) as ctx:
            store.bulk_create(
                [
                    {
                        "actor_id": "u_alice",
                        "action": "user.create",
                        "target": f"user:{i}",
                        "occurred_at": "2026-05-09T10:00:00Z",
                    }
                    for i in range(MAX_BULK + 1)
                ]
            )
        self.assertEqual(ctx.exception.code, "too_many_events")

    def test_bulk_empty_array(self) -> None:
        store = _store()
        with self.assertRaises(ValidationError) as ctx:
            store.bulk_create([])
        self.assertEqual(ctx.exception.code, "invalid_bulk")


class QueryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = create_default_store()

    def test_default_fixture_three_events(self) -> None:
        events = self.store.list_events()
        self.assertEqual(len(events), 3)
        # newest first
        self.assertEqual(events[0].action, "role.assign")
        self.assertEqual(events[-1].action, "user.create")

    def test_list_filter_by_actor(self) -> None:
        events = self.store.list_events(actor_id="u_alice")
        self.assertEqual({e.actor_id for e in events}, {"u_alice"})
        self.assertEqual(len(events), 2)

    def test_list_filter_by_action(self) -> None:
        events = self.store.list_events(action="role.assign")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor_id, "u_bob")

    def test_list_filter_by_since(self) -> None:
        cutoff = parse_iso("2026-05-09T10:06:00Z")
        events = self.store.list_events(since=cutoff)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].action, "role.assign")

    def test_list_filter_by_until(self) -> None:
        cutoff = parse_iso("2026-05-09T10:06:00Z")
        events = self.store.list_events(until=cutoff)
        self.assertEqual(len(events), 2)
        self.assertEqual({e.action for e in events}, {"user.create", "user.update"})

    def test_list_limit_must_be_in_range(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            self.store.list_events(limit=0)
        self.assertEqual(ctx.exception.code, "invalid_limit")
        with self.assertRaises(ValidationError):
            self.store.list_events(limit=MAX_LIMIT + 1)

    def test_actor_timeline_unknown_actor(self) -> None:
        with self.assertRaises(NotFoundError) as ctx:
            self.store.actor_timeline("u_nobody")
        self.assertEqual(ctx.exception.code, "actor_not_found")

    def test_target_history_returns_three(self) -> None:
        events = self.store.target_history("user:42")
        self.assertEqual(len(events), 3)
        self.assertEqual(events[0].action, "role.assign")

    def test_target_history_unknown(self) -> None:
        with self.assertRaises(NotFoundError) as ctx:
            self.store.target_history("user:404")
        self.assertEqual(ctx.exception.code, "target_not_found")


class MetricsTests(unittest.TestCase):
    def test_metrics_for_default_fixture(self) -> None:
        store = create_default_store()
        metrics = store.metrics()
        self.assertEqual(metrics["total_events"], 3)
        self.assertEqual(metrics["distinct_actors"], 2)
        self.assertEqual(metrics["distinct_targets"], 1)
        self.assertEqual(metrics["distinct_actions"], 3)
        self.assertEqual(
            metrics["actions"],
            {"user.create": 1, "user.update": 1, "role.assign": 1},
        )
        self.assertIsNotNone(metrics["last_recorded_at"])


if __name__ == "__main__":
    unittest.main()
