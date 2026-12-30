"""Unknown models are tested for vision with a tiny picture, lazily, and each is tested at most once."""
import struct
import types
import zlib

import pytest

import config
from llm import registry, vision


class _HttpError(Exception):
    def __init__(self, status_code):
        super().__init__("boom")
        self.status_code = status_code


class _Provider:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def describe_image(self, image, prompt, model=None, max_tokens=700):
        self.calls.append((model, image))
        reply = self.replies[model]
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def world(monkeypatch):
    """A profile with a saved config, a fake provider, and a probe that always paints red."""
    state = types.SimpleNamespace(cfg={"llm_profiles": [{"id": "p1", "model_vision": {}}]}, provider=_Provider({}))

    def load(models, model_vision=None, replies=None):
        state.provider.replies = replies or {}
        profile = {"id": "p1", "type": "openai", "models": models, "active_model": models[0]}
        if model_vision is not None:
            profile["model_vision"] = dict(model_vision)
            state.cfg["llm_profiles"][0]["model_vision"] = dict(model_vision)
        monkeypatch.setattr(registry, "MODEL_REGISTRY", {})
        monkeypatch.setattr(registry, "_active_profile", {})
        monkeypatch.setattr(registry, "_active_model", "")
        registry.load_profile(profile)

    def update(mutator):
        mutator(state.cfg)
        return state.cfg

    monkeypatch.setattr(registry, "get_provider", lambda model_id=None: state.provider)
    monkeypatch.setattr(config, "update_config", update)
    monkeypatch.setattr(vision, "secrets", types.SimpleNamespace(choice=lambda seq: "red"))
    state.load = load
    state.saved = lambda: state.cfg["llm_profiles"][0]["model_vision"]
    state.probed = lambda: [m for m, _ in state.provider.calls]
    return state


def test_probe_pass_marks_vision_true_and_persists(world):
    world.load(["house-vl", "deepseek"], replies={"house-vl": "Red", "deepseek": "I see a cat"})
    assert vision.pick_vision_model() == "house-vl"
    assert world.saved() == {"house-vl": True}
    assert registry.model_supports_vision("house-vl")


def test_probe_fail_definite_marks_false_and_persists(world):
    world.load(
        ["rejects", "blind", "mixed"],
        replies={"rejects": _HttpError(400), "blind": "I see a cat", "mixed": "Red and blue stripes"},
    )
    assert vision.pick_vision_model() is None
    assert world.saved() == {"rejects": False, "blind": False, "mixed": False}
    assert not registry.model_supports_vision("blind")


@pytest.mark.parametrize("failure", [TimeoutError("slow"), ConnectionError("down"), _HttpError(503), _HttpError(401), _HttpError(429)])
def test_transient_failure_is_not_persisted_and_is_retried(world, failure):
    world.load(["flaky"], replies={"flaky": failure})
    assert vision.pick_vision_model() is None
    assert world.saved() == {} and not registry.vision_known("flaky")
    world.provider.replies = {"flaky": "red"}
    assert vision.pick_vision_model() == "flaky"
    assert world.saved() == {"flaky": True}


def test_empty_answer_is_not_persisted(world):
    world.load(["quiet"], replies={"quiet": ""})
    assert vision.pick_vision_model() is None
    assert world.saved() == {}


def test_hand_set_entry_is_never_probed_or_overwritten(world):
    world.load(["a", "b"], model_vision={"a": False}, replies={"a": "red", "b": "I see a cat"})
    assert vision.pick_vision_model() is None
    assert world.probed() == ["b"]
    registry.record_vision("a", True)
    vision._persist_probe("a", True)
    assert world.saved()["a"] is False and not registry.model_supports_vision("a")


def test_hand_set_true_is_used_without_probing(world):
    world.load(["a", "b"], model_vision={"b": True}, replies={"a": "red"})
    assert vision.pick_vision_model() == "b"
    assert world.probed() == []


def test_gateway_metadata_entry_is_not_probed(world):
    discovered = {"meta-blind": False, "meta-seer": True}
    world.load(["meta-blind", "unlisted"], model_vision=discovered, replies={"unlisted": "I see a cat"})
    assert vision.pick_vision_model() is None
    assert world.probed() == ["unlisted"]
    world.load(["meta-blind", "meta-seer"], model_vision=discovered)
    assert vision.pick_vision_model() == "meta-seer" and world.probed() == ["unlisted"]


def test_probe_goes_cheapest_first_and_stops_at_first_pass(world):
    world.load(
        ["claude-sonnet-5", "house-vl", "claude-haiku-4-5"],
        replies={"claude-sonnet-5": "red", "house-vl": "red", "claude-haiku-4-5": "red"},
    )
    assert vision.pick_vision_model() == "claude-haiku-4-5"
    assert world.probed() == ["claude-haiku-4-5"]


def test_probe_continues_past_a_failure_to_the_next_model(world):
    world.load(
        ["claude-sonnet-5", "claude-haiku-4-5"],
        replies={"claude-sonnet-5": "red", "claude-haiku-4-5": "a cat"},
    )
    assert vision.pick_vision_model() == "claude-sonnet-5"
    assert world.probed() == ["claude-haiku-4-5", "claude-sonnet-5"]


def test_probes_per_call_are_bounded(world):
    models = [f"m{i}" for i in range(6)]
    world.load(models, replies={m: "a cat" for m in models})
    assert vision.pick_vision_model() is None
    assert len(world.probed()) == 3
    assert vision.pick_vision_model() is None
    assert len(world.probed()) == 6


def test_probe_is_bounded_in_time(world, monkeypatch):
    world.load(["m1", "m2"], replies={"m1": "a cat", "m2": "red"})
    clock = iter([0.0, 0.0, 999.0, 999.0])
    monkeypatch.setattr(vision.time, "monotonic", lambda: next(clock))
    assert vision.pick_vision_model() is None
    assert world.probed() == ["m1"]


def test_known_vision_model_means_no_probe(world):
    world.load(["a", "b"], model_vision={"b": True}, replies={"a": "red"})
    vision.pick_vision_model()
    assert world.probed() == []


def test_loading_a_profile_never_probes(world):
    world.load(["a", "b"], replies={"a": "red", "b": "red"})
    assert world.probed() == [] and world.saved() == {}


def test_probe_result_is_reused_not_probed_again(world):
    world.load(["a", "b"], replies={"a": "a cat", "b": "red"})
    assert vision.pick_vision_model() == "b"
    assert world.probed() == ["a", "b"]
    assert vision.pick_vision_model() == "b"
    assert world.probed() == ["a", "b"]


def test_definite_no_is_reused_not_probed_again(world):
    world.load(["a"], replies={"a": "a cat"})
    assert vision.pick_vision_model() is None
    assert vision.pick_vision_model() is None
    assert world.probed() == ["a"]


def test_probe_image_is_a_valid_solid_png():
    png = vision._solid_png((255, 0, 0), 8)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    width, height = struct.unpack(">II", png[16:24])
    assert (width, height) == (8, 8)
    idat = png.index(b"IDAT")
    length = struct.unpack(">I", png[idat - 4 : idat])[0]
    raw = zlib.decompress(png[idat + 4 : idat + 4 + length])
    assert raw[:4] == b"\x00\xff\x00\x00"


def test_describe_image_uses_a_probed_model(world):
    world.load(["a", "b"], replies={"a": "a cat", "b": "red"})
    world.provider.replies["b"] = "red"
    result = vision.describe_image(b"png", "describe")
    assert result == ("red", "b")
