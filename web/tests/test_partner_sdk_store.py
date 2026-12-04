import pytest
from partner_sdk.store import MAX_ITEMS, PENDING_TTL_S, SCOPES, SdkStore

ORIGIN = "https://synapse.example"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(clock):
    return SdkStore(clock=clock)


def approve(store, origin=ORIGIN, name="Synapse"):
    pid = store.request_pairing(name, origin)
    assert store.resolve(pid, True)
    return pid, store.pairing_status(pid, origin)["token"]


def test_pending_request_is_listed_for_the_shell(store):
    pid = store.request_pairing("Synapse", ORIGIN)
    assert store.pending_approvals() == [{"id": pid, "host_name": "Synapse", "origin": ORIGIN}]


def test_same_origin_reuses_its_pending_request(store):
    assert store.request_pairing("A", ORIGIN) == store.request_pairing("B", ORIGIN)
    assert len(store.pending_approvals()) == 1


def test_approval_delivers_the_token_once(store):
    pid, token = approve(store)
    assert token
    assert store.pairing_status(pid, ORIGIN) == {"state": "approved"}
    grant = store.authenticate(token, ORIGIN)
    assert grant.origin == ORIGIN and grant.scopes == SCOPES and not grant.is_ui


def test_status_is_unknown_for_another_origin(store):
    pid = store.request_pairing("Synapse", ORIGIN)
    assert store.pairing_status(pid, "https://evil.example") == {"state": "unknown"}
    assert store.pairing_status("nope", ORIGIN) == {"state": "unknown"}


def test_denied_request_never_yields_a_token(store):
    pid = store.request_pairing("Synapse", ORIGIN)
    assert store.resolve(pid, False)
    assert store.pairing_status(pid, ORIGIN) == {"state": "denied"}
    assert store.pending_approvals() == []


def test_pending_request_expires(store, clock):
    pid = store.request_pairing("Synapse", ORIGIN)
    clock.now = PENDING_TTL_S + 1
    assert store.pairing_status(pid, ORIGIN) == {"state": "expired"}
    assert store.pending_approvals() == []
    assert store.resolve(pid, True) is False


def test_resolving_twice_or_unknown_is_false(store):
    pid = store.request_pairing("Synapse", ORIGIN)
    assert store.resolve(pid, True)
    assert store.resolve(pid, True) is False
    assert store.resolve("nope", True) is False


def test_token_is_bound_to_its_origin(store):
    _, token = approve(store)
    assert store.authenticate(token, "https://evil.example") is None
    assert store.authenticate(token, None).origin == ORIGIN
    assert store.authenticate("aigator-fake-api-key", ORIGIN) is None


def test_new_approval_revokes_the_old_token(store):
    _, old = approve(store)
    _, new = approve(store)
    assert store.authenticate(old, ORIGIN) is None
    assert store.authenticate(new, ORIGIN) is not None


def test_revoke_origin_and_paired_origin(store):
    _, token = approve(store)
    assert store.is_paired_origin(ORIGIN)
    assert not store.is_paired_origin("https://other.example")
    store.revoke_origin(ORIGIN)
    assert not store.is_paired_origin(ORIGIN)
    assert store.authenticate(token, ORIGIN) is None


def test_shelf_add_remove_and_events(store):
    q = store.subscribe()
    item = store.add_item("Job 4821", "https://x.example/j/4821", "host")
    assert store.items() == [item]
    assert q.get_nowait() == {"type": "context", "action": "added", "item": item}
    assert store.remove_item(item["id"]) is True
    assert store.remove_item(item["id"]) is False
    assert q.get_nowait() == {"type": "context", "action": "removed", "item": item}
    store.unsubscribe(q)
    store.add_item("later", "", "user")
    assert q.empty()


def test_shelf_is_capped(store):
    for i in range(MAX_ITEMS):
        store.add_item(f"item {i}", "", "user")
    with pytest.raises(ValueError):
        store.add_item("one too many", "", "user")


def test_shell_commands_drain_in_order(store):
    store.enqueue_shell_command({"type": "rail.open"})
    store.enqueue_shell_command({"type": "rail.close"})
    assert store.drain_shell_commands() == [{"type": "rail.open"}, {"type": "rail.close"}]
    assert store.drain_shell_commands() == []


def test_host_window_handle(store):
    assert store.host_window() is None
    store.set_host_window(4242)
    assert store.host_window() == 4242
    store.reset()
    assert store.host_window() is None
