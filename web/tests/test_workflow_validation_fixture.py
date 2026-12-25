"""The shared validation cases: the Python validator and the builder page's JS port must both reproduce them."""
import json
from pathlib import Path

import pytest

from workflow_compiler import validate_graph

CASES = json.loads((Path(__file__).resolve().parent / "fixtures" / "workflow_validation_cases.json")
                   .read_text(encoding="utf-8"))


@pytest.mark.parametrize("cfg,expected", [({}, True), ({"workflow_flow_nodes": True}, True),
                                          ({"workflow_flow_nodes": False}, False)])
def test_flow_nodes_are_on_unless_config_switches_them_off(monkeypatch, cfg, expected):
    import config
    from workflow_compiler import flow_enabled

    monkeypatch.setattr(config, "_read_config_file", lambda: cfg)
    assert flow_enabled() is expected


@pytest.mark.parametrize("bad", [
    {"nodes": [{"id": "a", "type": ["x"]}], "edges": []},
    {"nodes": [{"id": "a", "type": "trigger"}], "edges": [{"source": [1], "target": "a"}]},
    {"nodes": [{"id": "a", "type": "trigger"}], "edges": [{"source": "a", "target": {"x": 1}}]},
])
def test_unhashable_ids_and_types_are_reported_not_raised(bad):
    assert validate_graph(bad)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_validate_graph_matches_fixture(case):
    got = validate_graph(case["graph"], flow_enabled=case["flow_enabled"])
    assert [(i["code"], i["node_id"], i["message"]) for i in got] == \
           [(i["code"], i["node_id"], i["message"]) for i in case["expected"]]
