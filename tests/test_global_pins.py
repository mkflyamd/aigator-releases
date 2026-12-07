import pathlib
import sys
import threading

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest
from fastapi.testclient import TestClient

from app import app
from security import get_csrf_token
from skills.context import state


@pytest.fixture(autouse=True)
def isolated_pins(monkeypatch, tmp_path):
    monkeypatch.setattr(state, "pinned_contexts", {"default": {}})
    monkeypatch.setattr(state, "_PINS_FILE", tmp_path / "pinned_contexts.json")


def _pin(ctx="tabA", source="jira", item_id="KEY-1", label="Epic", **meta):
    state.set_pin(source, item_id, label, meta, ctx)


class TestGlobalState:
    def test_global_pin_shows_in_every_tab(self):
        _pin("tabA")
        assert state.set_pin_scope("jira", "KEY-1", "global", "tabA")["moved"] is True
        for tab in ("tabA", "tabB", "tabC"):
            pins = state.get_pins(tab)
            assert [p["id"] for p in pins] == ["KEY-1"]
            assert pins[0]["scope"] == "global"

    def test_global_pins_come_first_and_only_they_are_tagged(self):
        _pin("tabA", item_id="KEY-1")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        _pin("tabB", item_id="KEY-2", label="Local")
        pins = state.get_pins("tabB")
        assert [p["id"] for p in pins] == ["KEY-1", "KEY-2"]
        assert pins[0]["scope"] == "global"
        assert "scope" not in pins[1]

    def test_scope_tag_is_not_persisted(self):
        _pin("tabA")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        stored = state.pinned_contexts[state.GLOBAL_CONTEXT_ID]["jira::KEY-1"]
        assert "scope" not in stored
        assert "scope" not in state._PINS_FILE.read_text(encoding="utf-8")

    def test_item_in_tab_and_global_appears_once_as_global(self):
        _pin("tabA")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        _pin("tabB")
        pins = state.get_pins("tabB")
        assert len(pins) == 1
        assert pins[0]["scope"] == "global"

    def test_demote_lands_on_calling_tab_only(self):
        _pin("tabA")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        assert state.set_pin_scope("jira", "KEY-1", "tab", "tabB")["moved"] is True
        assert [p["id"] for p in state.get_pins("tabB")] == ["KEY-1"]
        assert "scope" not in state.get_pins("tabB")[0]
        assert state.get_pins("tabA") == []
        assert state.get_pins("tabC") == []

    def test_meta_survives_promote_and_demote(self):
        _pin("tabA", url="https://example.invalid/KEY-1")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        state.set_pin_scope("jira", "KEY-1", "tab", "tabB")
        pin = state.get_pins("tabB")[0]
        assert pin["meta"] == {"url": "https://example.invalid/KEY-1"}
        assert pin["label"] == "Epic"

    def test_unknown_pin_reports_not_moved(self):
        assert state.set_pin_scope("jira", "NOPE", "global", "tabA")["moved"] is False
        assert state.set_pin_scope("jira", "NOPE", "tab", "tabA")["moved"] is False

    def test_failed_write_reports_not_moved_and_rolls_back(self, monkeypatch):
        _pin("tabA")
        monkeypatch.setattr(state, "_save", lambda: False)
        assert state.set_pin_scope("jira", "KEY-1", "global", "tabA")["moved"] is False
        assert "jira::KEY-1" in state.pinned_contexts["tabA"]
        assert "jira::KEY-1" not in state.pinned_contexts.get(state.GLOBAL_CONTEXT_ID, {})

    def test_save_replaces_the_file_atomically(self):
        _pin("tabA")
        assert not state._PINS_FILE.with_name("pinned_contexts.json.tmp").exists()
        assert "KEY-1" in state._PINS_FILE.read_text(encoding="utf-8")

    def test_promote_is_idempotent(self):
        _pin("tabA")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        assert state.set_pin_scope("jira", "KEY-1", "global", "tabB")["moved"] is True
        assert list(state.pinned_contexts[state.GLOBAL_CONTEXT_ID]) == ["jira::KEY-1"]

    def test_include_global_false_returns_tab_pins_only(self):
        _pin("tabA", item_id="KEY-1")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        _pin("tabA", item_id="KEY-2", label="Local")
        assert [p["id"] for p in state.get_pins("tabA", include_global=False)] == ["KEY-2"]

    def test_remove_with_global_scope_deletes_everywhere(self):
        _pin("tabA")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        result = state.remove_pin("jira", "KEY-1", "tabB", scope="global")
        assert result["unpinned"] is True
        assert state.get_pins("tabA") == []
        assert state.get_pins("tabB") == []

    def test_remove_with_global_scope_also_clears_other_tabs_own_copies(self):
        _pin("tabA")
        _pin("tabB")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        result = state.remove_pin("jira", "KEY-1", "tabC", scope="global")
        assert result["unpinned"] is True
        assert state.get_pins("tabA") == []
        assert state.get_pins("tabB") == []
        assert state.get_pins("tabC") == []

    def test_remove_with_tab_scope_leaves_global_alone(self):
        _pin("tabA")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        result = state.remove_pin("jira", "KEY-1", "tabB")
        assert result["unpinned"] is False
        assert [p["id"] for p in state.get_pins("tabB")] == ["KEY-1"]

    def test_clearing_a_tab_leaves_global_pins(self):
        _pin("tabA")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        _pin("tabB", item_id="KEY-2", label="Local")
        state.clear_pins("tabB")
        assert [p["id"] for p in state.get_pins("tabB")] == ["KEY-1"]


def _csrf():
    return {"X-CSRF-Token": get_csrf_token("testserver")}


def _client():
    return TestClient(app)


def _post_pin(client, ctx="tabA", item_id="KEY-1", label="Epic"):
    r = client.post(
        "/api/context/pin",
        json={"source": "jira", "id": item_id, "label": label, "meta": {}, "context_id": ctx},
    )
    assert r.status_code == 200, r.text


class TestGlobalRoutes:
    def test_scope_route_requires_csrf(self):
        client = _client()
        _post_pin(client)
        r = client.post(
            "/api/context/pin/scope",
            json={"source": "jira", "id": "KEY-1", "scope": "global", "context_id": "tabA"},
        )
        assert r.status_code == 403

    def test_scope_round_trip(self):
        client = _client()
        _post_pin(client)
        r = client.post(
            "/api/context/pin/scope",
            headers=_csrf(),
            json={"source": "jira", "id": "KEY-1", "scope": "global", "context_id": "tabA"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["moved"] is True
        seen_from_b = client.get("/api/context/pins", params={"context_id": "tabB"}).json()
        assert [p["id"] for p in seen_from_b] == ["KEY-1"]
        assert seen_from_b[0]["scope"] == "global"

        r = client.post(
            "/api/context/pin/scope",
            headers=_csrf(),
            json={"source": "jira", "id": "KEY-1", "scope": "tab", "context_id": "tabB"},
        )
        assert r.json()["moved"] is True
        b = client.get("/api/context/pins", params={"context_id": "tabB"}).json()
        assert [p["id"] for p in b] == ["KEY-1"]
        assert "scope" not in b[0]
        assert client.get("/api/context/pins", params={"context_id": "tabA"}).json() == []

    def test_scope_route_rejects_unknown_scope(self):
        r = _client().post(
            "/api/context/pin/scope",
            headers=_csrf(),
            json={"source": "jira", "id": "KEY-1", "scope": "everywhere", "context_id": "tabA"},
        )
        assert r.status_code == 422

    def test_unpin_with_global_scope_removes_from_all_tabs(self):
        client = _client()
        _post_pin(client)
        client.post(
            "/api/context/pin/scope",
            headers=_csrf(),
            json={"source": "jira", "id": "KEY-1", "scope": "global", "context_id": "tabA"},
        )
        r = client.delete(
            "/api/context/pin/jira/KEY-1",
            headers=_csrf(),
            params={"context_id": "tabB", "scope": "global"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["unpinned"] is True
        for tab in ("tabA", "tabB"):
            assert client.get("/api/context/pins", params={"context_id": tab}).json() == []

    def test_unpin_without_scope_leaves_global_pin_in_place(self):
        client = _client()
        _post_pin(client)
        client.post(
            "/api/context/pin/scope",
            headers=_csrf(),
            json={"source": "jira", "id": "KEY-1", "scope": "global", "context_id": "tabA"},
        )
        r = client.delete(
            "/api/context/pin/jira/KEY-1",
            headers=_csrf(),
            params={"context_id": "tabB"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["unpinned"] is False
        pins = client.get("/api/context/pins", params={"context_id": "tabB"}).json()
        assert [p["id"] for p in pins] == ["KEY-1"]
        assert pins[0]["scope"] == "global"

    def test_clone_copies_only_the_tabs_own_pins(self):
        client = _client()
        _post_pin(client, item_id="KEY-1")
        client.post(
            "/api/context/pin/scope",
            headers=_csrf(),
            json={"source": "jira", "id": "KEY-1", "scope": "global", "context_id": "tabA"},
        )
        _post_pin(client, item_id="KEY-2", label="Local")
        r = client.post(
            "/api/context/pins/clone",
            json={"from_context_id": "tabA", "to_context_id": "tabC"},
        )
        assert r.json() == {"ok": True, "cloned": 1}
        assert [p["id"] for p in state.get_pins("tabC", include_global=False)] == ["KEY-2"]


class TestStaleGlobalDelete:
    def test_global_delete_after_demote_keeps_the_tab_local_pin(self):
        _pin("tabA")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        state.set_pin_scope("jira", "KEY-1", "tab", "tabB")
        result = state.remove_pin("jira", "KEY-1", "tabA", scope="global")
        assert result["unpinned"] is False
        assert result["error"] == state.NOT_GLOBAL
        assert [p["id"] for p in state.get_pins("tabB")] == ["KEY-1"]

    def test_stale_global_delete_route_answers_409_and_keeps_the_pin(self):
        client = _client()
        _post_pin(client)
        scope = lambda s, c: client.post(  # noqa: E731
            "/api/context/pin/scope",
            headers=_csrf(),
            json={"source": "jira", "id": "KEY-1", "scope": s, "context_id": c},
        )
        scope("global", "tabA")
        scope("tab", "tabB")
        r = client.delete(
            "/api/context/pin/jira/KEY-1",
            headers=_csrf(),
            params={"context_id": "tabA", "scope": "global"},
        )
        assert r.status_code == 409
        assert [p["id"] for p in state.get_pins("tabB")] == ["KEY-1"]


class TestConcurrentReadsAndWrites:
    def test_readers_never_see_a_writer_mid_update(self):
        errors = []
        stop = threading.Event()

        def writer():
            try:
                for i in range(1500):
                    ctx = f"tab{i % 7}"
                    state.set_pin("jira", f"K-{i}", "x", {"n": i}, ctx)
                    state.set_pin_scope("jira", f"K-{i}", "global", ctx)
                    state.remove_pin("jira", f"K-{i}", ctx, scope="global")
                    state.clear_pins(f"gone{i % 3}")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                stop.set()

        def reader():
            try:
                while not stop.is_set():
                    for i in range(7):
                        state.get_pins(f"tab{i}")
                    state.find_slack_channel_for_ts("1.1")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer)] + [
            threading.Thread(target=reader) for _ in range(3)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert errors == []

    def test_get_pins_returns_a_copy(self):
        _pin("tabA", url="https://example.invalid/KEY-1")
        pins = state.get_pins("tabA")
        pins[0]["meta"]["url"] = "changed"
        pins[0]["label"] = "changed"
        pins.clear()
        stored = state.pinned_contexts["tabA"]["jira::KEY-1"]
        assert stored["label"] == "Epic"
        assert stored["meta"] == {"url": "https://example.invalid/KEY-1"}


class TestFailedPersistence:
    def test_set_pin_failure_rolls_back_a_new_pin(self, monkeypatch):
        monkeypatch.setattr(state, "_save", lambda: False)
        result = state.set_pin("jira", "KEY-1", "Epic", {}, "tabNew")
        assert result["pinned"] is False
        assert result["error"] == state.SAVE_FAILED
        assert "tabNew" not in state.pinned_contexts

    def test_set_pin_failure_restores_the_previous_pin(self, monkeypatch):
        _pin("tabA", label="Old")
        monkeypatch.setattr(state, "_save", lambda: False)
        result = state.set_pin("jira", "KEY-1", "New", {}, "tabA")
        assert result["pinned"] is False
        assert state.pinned_contexts["tabA"]["jira::KEY-1"]["label"] == "Old"

    def test_remove_failure_restores_every_removed_copy(self, monkeypatch):
        _pin("tabA")
        _pin("tabB")
        state.set_pin_scope("jira", "KEY-1", "global", "tabA")
        monkeypatch.setattr(state, "_save", lambda: False)
        result = state.remove_pin("jira", "KEY-1", "tabC", scope="global")
        assert result["unpinned"] is False
        assert result["error"] == state.SAVE_FAILED
        assert "jira::KEY-1" in state.pinned_contexts[state.GLOBAL_CONTEXT_ID]
        assert "jira::KEY-1" in state.pinned_contexts["tabB"]

    def test_clear_failure_restores_the_tab(self, monkeypatch):
        _pin("tabA")
        monkeypatch.setattr(state, "_save", lambda: False)
        result = state.clear_pins("tabA")
        assert result["cleared"] == 0
        assert result["error"] == state.SAVE_FAILED
        assert "jira::KEY-1" in state.pinned_contexts["tabA"]

    def test_save_failure_is_logged(self, monkeypatch, caplog, tmp_path):
        blocker = tmp_path / "blocker"
        blocker.write_text("a file, not a folder", encoding="utf-8")
        monkeypatch.setattr(state, "_PINS_FILE", blocker / "pins.json")
        _pin("tabA")
        assert "Could not save pinned contexts" in caplog.text

    def test_routes_report_the_failure_instead_of_success(self, monkeypatch):
        client = _client()
        _post_pin(client)
        monkeypatch.setattr(state, "_save", lambda: False)
        r = client.post(
            "/api/context/pin",
            json={"source": "jira", "id": "KEY-2", "label": "x", "meta": {}, "context_id": "tabA"},
        )
        assert r.status_code == 500
        r = client.post(
            "/api/context/pin/scope",
            headers=_csrf(),
            json={"source": "jira", "id": "KEY-1", "scope": "global", "context_id": "tabA"},
        )
        assert r.status_code == 500
        r = client.delete(
            "/api/context/pin/jira/KEY-1", headers=_csrf(), params={"context_id": "tabA"}
        )
        assert r.status_code == 500
        r = client.delete("/api/context/pins", headers=_csrf(), params={"context_id": "tabA"})
        assert r.status_code == 500
        assert [p["id"] for p in state.get_pins("tabA")] == ["KEY-1"]
