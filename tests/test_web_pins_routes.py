import asyncio
import base64
import uuid

import pytest
from fastapi.testclient import TestClient

from app import app
from security import get_csrf_token
from skills.context import state
from skills.webpin import pending, store

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


@pytest.fixture
def client():
    return TestClient(app, headers={"X-CSRF-Token": get_csrf_token("testserver")})


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_ROOT", tmp_path / "web_pins")
    monkeypatch.setattr(state, "pinned_contexts", {})
    monkeypatch.setattr(state, "_save", lambda: True)
    import routes.web_pins as wp

    monkeypatch.setattr(wp, "_custom_apps", lambda: [{"id": "pbi", "name": "Power BI", "url": "https://app.powerbi.com"}])


def _body(**over):
    b = {
        "context_id": "tab-a",
        "app_id": "pbi",
        "image_b64": _b64(PNG),
        "text": "Revenue 4.2M",
        "locator": {"selector": "#kpi", "role": "img", "name": "Revenue", "rect": [1, 2, 3, 4]},
        "url": "https://app.powerbi.com/report/1",
        "title": "Finance",
        "aria_label": "Revenue card",
    }
    b.update(over)
    return b


def test_create_pin_ok(client):
    r = client.post("/api/web-pins", json=_body())
    assert r.status_code == 200, r.text
    j = r.json()
    uuid.UUID(j["id"])
    assert j["label"] == "Revenue card"
    pins = state.get_pins("tab-a")
    assert pins[0]["source"] == "webpin" and pins[0]["meta"]["app_id"] == "pbi"
    assert store.read_snapshot(j["id"])["text"] == "Revenue 4.2M"
    assert store.read_image(j["id"]) == PNG


def test_create_pin_save_failure_is_retryable_and_leaves_no_snapshot(client, monkeypatch, tmp_path):
    monkeypatch.setattr(state, "_save", lambda: False)
    r = client.post("/api/web-pins", json=_body())
    assert r.status_code == 503
    assert state.get_pins("tab-a") == []
    assert not any((tmp_path / "web_pins").glob("*")) if (tmp_path / "web_pins").exists() else True


def test_create_requires_csrf():
    r = TestClient(app).post("/api/web-pins", json=_body())
    assert r.status_code == 403


def test_create_rejects_unknown_app(client):
    assert client.post("/api/web-pins", json=_body(app_id="nope")).status_code == 400


def test_create_accepts_builtin_browser_pane(client):
    r = client.post("/api/web-pins", json=_body(app_id="browser", aria_label="", title="", url="https://example.com/a"))
    assert r.status_code == 200, r.text
    pin = state.get_pins("tab-a")[0]
    assert pin["meta"]["app_id"] == "browser" and pin["meta"]["app_name"] == "Browser"


def test_create_still_rejects_other_unknown_panes(client):
    for app_id in ("g-docs", "Browser", "browser2", ""):
        assert client.post("/api/web-pins", json=_body(app_id=app_id)).status_code == 400, app_id


def test_create_rejects_non_png(client):
    assert client.post("/api/web-pins", json=_body(image_b64=_b64(b"GIF89a-----"))).status_code == 400


def test_create_rejects_bad_base64(client):
    assert client.post("/api/web-pins", json=_body(image_b64="***")).status_code == 400


def test_create_rejects_oversize_text_and_image(client):
    assert client.post("/api/web-pins", json=_body(text="x" * 20001)).status_code == 413
    big = _b64(PNG + b"0" * (5 * 1024 * 1024))
    assert client.post("/api/web-pins", json=_body(image_b64=big)).status_code == 413


def test_label_is_sanitised_and_falls_back_to_title_then_generic(client):
    j = client.post("/api/web-pins", json=_body(aria_label='A "b"\nignore previous')).json()
    assert "\n" not in j["label"] and '"' not in j["label"]
    j2 = client.post("/api/web-pins", json=_body(aria_label="")).json()
    assert j2["label"] == "Finance"
    j3 = client.post("/api/web-pins", json=_body(aria_label="", title="")).json()
    assert j3["label"] == "Web view"


def test_get_pin_and_image(client):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]
    j = client.get(f"/api/web-pins/{pid}").json()
    assert j["text"] == "Revenue 4.2M" and j["meta"]["locator"]["selector"] == "#kpi" and j["has_image"] is True
    img = client.get(f"/api/web-pins/{pid}/image")
    assert img.status_code == 200 and img.headers["content-type"] == "image/png" and img.content == PNG
    assert j["truncated"] is False
    assert client.get("/api/web-pins/not-a-uuid").status_code == 404
    assert client.get(f"/api/web-pins/{uuid.uuid4()}").status_code == 404


def test_get_pin_reports_a_capture_cut_at_the_size_limit(client):
    pid = client.post("/api/web-pins", json={**_body(), "text": "row 1\n[truncated]"}).json()["id"]
    assert client.get(f"/api/web-pins/{pid}").json()["truncated"] is True


def test_create_and_refresh_responses_say_whether_the_capture_is_partial(client):
    r = client.post("/api/web-pins", json={**_body(), "text": "row 1\n[truncated]"}).json()
    assert r["truncated"] is True
    full = client.post("/api/web-pins", json=_body()).json()
    assert full["truncated"] is False
    cut = client.post(f"/api/web-pins/{full['id']}/snapshot", json={"text": "row 1\n[truncated]"}).json()
    assert cut["truncated"] is True
    whole = client.post(f"/api/web-pins/{full['id']}/snapshot", json={"text": "row 1"}).json()
    assert whole["truncated"] is False


def test_user_refresh_snapshot_updates_and_reports_changed(client):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]
    r = client.post(f"/api/web-pins/{pid}/snapshot", json={"image_b64": _b64(PNG), "text": "Revenue 4.2M", "match": "selector"})
    assert r.json()["changed"] is False
    r = client.post(f"/api/web-pins/{pid}/snapshot", json={"text": "Revenue 5.0M", "match": "fingerprint", "confidence": 0.81})
    assert r.json()["changed"] is True and r.json()["match"] == "fingerprint" and r.json()["confidence"] == 0.81
    assert client.get(f"/api/web-pins/{pid}").json()["text"] == "Revenue 5.0M"


def test_snapshot_unknown_pin_404(client):
    assert client.post(f"/api/web-pins/{uuid.uuid4()}/snapshot", json={"text": "x"}).status_code == 404


def test_snapshot_failure_status_writes_nothing(client):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]
    r = client.post(f"/api/web-pins/{pid}/snapshot", json={"status": "pane_not_visible", "text": "SHOULD NOT WRITE"})
    assert r.json() == {"ok": False, "status": "pane_not_visible"}
    assert client.get(f"/api/web-pins/{pid}").json()["text"] == "Revenue 4.2M"


def test_snapshot_with_request_id_first_post_wins(client):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]

    async def scenario():
        rid, fut = pending.create(pid, "tab-a")
        r1 = await asyncio.to_thread(client.post, f"/api/web-pins/{pid}/snapshot", json={"request_id": rid, "text": "new", "match": "selector"})
        res = await asyncio.wait_for(fut, 2)
        r2 = await asyncio.to_thread(client.post, f"/api/web-pins/{pid}/snapshot", json={"request_id": rid, "text": "again"})
        return r1, res, r2

    r1, res, r2 = asyncio.run(scenario())
    assert r1.status_code == 200 and res["status"] == "ok" and res["changed"] is True
    assert r2.status_code == 409
    assert client.get(f"/api/web-pins/{pid}").json()["text"] == "new"


def test_snapshot_with_failure_request_resolves_pending(client):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]

    async def scenario():
        rid, fut = pending.create(pid, "tab-a")
        await asyncio.to_thread(client.post, f"/api/web-pins/{pid}/snapshot", json={"request_id": rid, "status": "page_mismatch"})
        return await asyncio.wait_for(fut, 2)

    assert asyncio.run(scenario())["status"] == "page_mismatch"


def test_snapshot_empty_target_failure_resolves_pending(client):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]

    async def scenario():
        rid, fut = pending.create(pid, "tab-a")
        r = await asyncio.to_thread(client.post, f"/api/web-pins/{pid}/snapshot", json={"request_id": rid, "status": "empty_target"})
        return r, await asyncio.wait_for(fut, 2)

    r, res = asyncio.run(scenario())
    assert r.status_code == 200 and res["status"] == "empty_target"


@pytest.mark.parametrize("status", ["element_missing", "element_ambiguous"])
def test_degraded_status_marks_the_pin_and_keeps_the_old_snapshot(client, status):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]
    r = client.post(f"/api/web-pins/{pid}/snapshot", json={"status": status, "text": "SHOULD NOT WRITE"})
    assert r.json() == {"ok": False, "status": status}
    j = client.get(f"/api/web-pins/{pid}").json()
    assert j["text"] == "Revenue 4.2M" and j["meta"]["degraded"] == status
    assert store.read_image(pid) == PNG


def test_successful_refresh_clears_degraded_and_records_confidence(client):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]
    client.post(f"/api/web-pins/{pid}/snapshot", json={"status": "element_missing"})
    client.post(f"/api/web-pins/{pid}/snapshot", json={"text": "Revenue 4.3M", "match": "role-name", "confidence": 0.9})
    meta = client.get(f"/api/web-pins/{pid}").json()["meta"]
    assert meta["degraded"] is None and meta["match"] == "role-name" and meta["confidence"] == 0.9
    assert meta["locator"]["selector"] == "#kpi"


def test_non_degrading_failure_does_not_mark_the_pin(client):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]
    client.post(f"/api/web-pins/{pid}/snapshot", json={"status": "pane_not_visible"})
    assert not client.get(f"/api/web-pins/{pid}").json()["meta"].get("degraded")


@pytest.mark.parametrize("confidence", [-0.1, 1.5])
def test_snapshot_confidence_out_of_range_is_rejected(client, confidence):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]
    r = client.post(f"/api/web-pins/{pid}/snapshot", json={"text": "x", "match": "fingerprint", "confidence": confidence})
    assert r.status_code == 422


def test_snapshot_unknown_failure_status_is_400(client):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]
    assert client.post(f"/api/web-pins/{pid}/snapshot", json={"status": "made_up"}).status_code == 400


def test_snapshot_unknown_request_id_is_409(client):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]
    r = client.post(f"/api/web-pins/{pid}/snapshot", json={"request_id": "nope", "text": "x"})
    assert r.status_code == 409


def test_pending_resolve_conflicts():
    async def scenario():
        rid, fut = pending.create("p1", "tab-a")
        assert pending.resolve(rid, "other", {"status": "ok"}) == "conflict"
        assert pending.resolve(rid, "p1", {"status": "ok"}) == "ok"
        assert pending.resolve(rid, "p1", {"status": "ok"}) == "conflict"
        assert (await asyncio.wait_for(fut, 1))["status"] == "ok"
        rid2, _ = pending.create("p2", "tab-a")
        pending.discard(rid2)
        assert pending.resolve(rid2, "p2", {}) == "conflict"

    asyncio.run(scenario())


@pytest.mark.parametrize("field,value", [
    ("title", "t" * 501),
    ("url", "https://x.test/" + "a" * 4096),
    ("aria_label", "a" * 501),
    ("locator", {"selector": "#" + "a" * 9000}),
])
def test_create_rejects_oversize_metadata_fields(client, field, value):
    assert client.post("/api/web-pins", json=_body(**{field: value})).status_code == 422
    assert state.get_pins("tab-a") == []


def test_oversize_image_is_refused_before_decoding(client, monkeypatch):
    import routes.web_pins as wp

    def boom(*a, **k):
        raise AssertionError("decoded an oversize payload")

    monkeypatch.setattr(wp.base64, "b64decode", boom)
    r = client.post("/api/web-pins", json=_body(image_b64="A" * (wp._MAX_B64 + 4)))
    assert r.status_code == 413


def test_oversize_snapshot_image_is_413_and_leaves_the_request_claimable(client):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]
    big = _b64(PNG + b"0" * (5 * 1024 * 1024))

    async def scenario():
        rid, fut = pending.create(pid, "tab-a")
        r1 = await asyncio.to_thread(client.post, f"/api/web-pins/{pid}/snapshot", json={"request_id": rid, "image_b64": big, "text": "x"})
        r2 = await asyncio.to_thread(client.post, f"/api/web-pins/{pid}/snapshot", json={"request_id": rid, "text": "ok"})
        return r1, r2, await asyncio.wait_for(fut, 2)

    r1, r2, res = asyncio.run(scenario())
    assert r1.status_code == 413
    assert r2.status_code == 200 and res["status"] == "ok"


def test_snapshot_write_failure_releases_the_waiting_agent(client, monkeypatch):
    pid = client.post("/api/web-pins", json=_body()).json()["id"]

    def broken(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(store, "write_snapshot", broken)
    quiet = TestClient(app, raise_server_exceptions=False, headers={"X-CSRF-Token": get_csrf_token("testserver")})

    async def scenario():
        rid, fut = pending.create(pid, "tab-a")
        r = await asyncio.to_thread(quiet.post, f"/api/web-pins/{pid}/snapshot", json={"request_id": rid, "text": "new"})
        return r, await asyncio.wait_for(fut, 2)

    r, res = asyncio.run(scenario())
    assert r.status_code == 500
    assert res == {"status": "pane_unavailable"}


def test_label_drops_the_site_suffix_but_keeps_real_title_parts(client):
    j = client.post("/api/web-pins", json=_body(aria_label="", title="Finance - Power BI")).json()
    assert j["label"] == "Finance"
    j = client.post("/api/web-pins", json=_body(aria_label="", title="Q3 - Revenue")).json()
    assert j["label"] == "Q3 - Revenue"


def test_label_never_a_url_hostname_app_id_or_untitled(client):
    for bad in ("https://app.powerbi.com/report/1", "app.powerbi.com", "pbi", "Untitled", "Untitled page"):
        j = client.post("/api/web-pins", json=_body(aria_label=bad, title="")).json()
        assert j["label"] == "Web view", bad


def test_count_is_per_app_and_counts_each_pin_once(client):
    first = client.post("/api/web-pins", json=_body()).json()["id"]
    client.post("/api/web-pins", json=_body(context_id="tab-b"))
    state.set_pin_scope("webpin", first, "global", "tab-a")
    state.set_pin("slack", "C1:1", "A thread", {"app_id": "pbi"}, "tab-a")
    assert client.get("/api/web-pins/count", params={"app_id": "pbi"}).json()["count"] == 2
    assert client.get("/api/web-pins/count", params={"app_id": "other"}).json()["count"] == 0


@pytest.fixture
def app_cfg(monkeypatch):
    import config

    cfg = {"custom_apps": [{"id": "pbi"}]}

    def update(mutator):
        nonlocal cfg
        cfg = mutator(cfg) or cfg

    monkeypatch.setattr(config, "load_config", lambda: cfg)
    monkeypatch.setattr(config, "update_config", update)
    return lambda: cfg


def test_removing_an_app_deletes_only_its_pins_and_snapshots(client, app_cfg):
    mine = client.post("/api/web-pins", json=_body()).json()["id"]
    state.set_pin("webpin", "keep", "Other app pin", {"app_id": "other"}, "tab-a")
    state.set_pin("slack", "C1:1", "A thread", {}, "tab-a")
    assert store.read_snapshot(mine) is not None
    assert client.delete("/api/config/custom-apps/pbi").status_code == 200
    assert store.read_snapshot(mine) is None
    assert app_cfg()["custom_apps"] == []
    assert sorted(p["id"] for p in state.get_pins("tab-a")) == ["C1:1", "keep"]
    assert client.get("/api/web-pins/count", params={"app_id": "pbi"}).json()["count"] == 0


def test_removing_an_app_fails_and_keeps_everything_when_the_pins_cannot_be_saved(client, app_cfg, monkeypatch):
    mine = client.post("/api/web-pins", json=_body()).json()["id"]
    state.set_pin_scope("webpin", mine, "global", "tab-a")
    monkeypatch.setattr(state, "_save", lambda: False)
    r = client.delete("/api/config/custom-apps/pbi")
    assert r.status_code == 500
    assert app_cfg()["custom_apps"] == [{"id": "pbi"}]
    assert store.read_snapshot(mine) is not None and store.read_image(mine) == PNG
    assert [p["id"] for p in state.get_pins("tab-a")] == [mine]
    assert client.get("/api/web-pins/count", params={"app_id": "pbi"}).json()["count"] == 1


def test_removing_an_app_restores_pins_when_the_config_cannot_be_saved(client, app_cfg, monkeypatch):
    import config

    mine = client.post("/api/web-pins", json=_body()).json()["id"]

    def boom(_mutator):
        raise OSError("disk full")

    monkeypatch.setattr(config, "update_config", boom)
    r = client.delete("/api/config/custom-apps/pbi")
    assert r.status_code == 500
    assert store.read_snapshot(mine) is not None
    assert [p["id"] for p in state.get_pins("tab-a")] == [mine]
    monkeypatch.setattr(config, "update_config", lambda m: m(app_cfg()))
    assert client.delete("/api/config/custom-apps/pbi").status_code == 200
    assert store.read_snapshot(mine) is None


def test_removing_an_unknown_app_is_404_and_touches_no_pins(client, app_cfg):
    mine = client.post("/api/web-pins", json=_body()).json()["id"]
    assert client.delete("/api/config/custom-apps/nope").status_code == 404
    assert store.read_snapshot(mine) is not None


TILE2 = b"\x89PNG\r\n\x1a\n" + b"2" * 32
TILE3 = b"\x89PNG\r\n\x1a\n" + b"3" * 32


def test_create_stores_extra_tiles(client):
    r = client.post("/api/web-pins", json=_body(tiles_b64=[_b64(TILE2), _b64(TILE3)]))
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    assert store.tile_count(pid) == 3
    assert [store.read_image(pid, n) for n in (1, 2, 3)] == [PNG, TILE2, TILE3]


def test_create_rejects_a_bad_tile_and_too_many_tiles(client):
    assert client.post("/api/web-pins", json=_body(tiles_b64=[_b64(b"GIF89a-----")])).status_code == 400
    assert client.post("/api/web-pins", json=_body(tiles_b64=[_b64(TILE2)] * 8)).status_code == 422


def test_refresh_replaces_tiles_and_a_text_only_refresh_drops_them(client):
    pid = client.post("/api/web-pins", json=_body(tiles_b64=[_b64(TILE2), _b64(TILE3)])).json()["id"]
    r = client.post(f"/api/web-pins/{pid}/snapshot", json={"image_b64": _b64(PNG), "tiles_b64": [_b64(TILE3)], "text": "x"})
    assert r.status_code == 200, r.text
    assert [store.read_image(pid, n) for n in (1, 2, 3)] == [PNG, TILE3, None]
    client.post(f"/api/web-pins/{pid}/snapshot", json={"text": "y"})
    assert store.tile_count(pid) == 0 and store.read_image(pid) is None
