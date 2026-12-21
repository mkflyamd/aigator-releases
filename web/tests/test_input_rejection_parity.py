"""The agent loop must skip the running indicator for exactly the calls execute_tool rejects (#25).

agent_loop._input_rejection decides whether to announce "Running ..." before awaiting a tool. It must
agree with execute_tool, which is what actually runs or rejects the call: a call the loop thinks will
run but execute_tool rejects leaves a phantom "Running ..." with nothing behind it, and a call the loop
skips but execute_tool runs hides a real step. Both now read the required-args rule from
tool_validation.missing_required_args, so this parity test guards against the two drifting apart.
"""

import asyncio

import app
import shared
from agent_loop import _input_rejection
from tool_validation import missing_required_args


def _rejected_by_execute_tool(name, inputs):
    res = asyncio.run(app.execute_tool(name, inputs))
    return isinstance(res, dict) and res.get("error") in ("missing_required_params", "invalid_tool_input")


def _with_tool(name, fn, schema=None):
    shared.TOOL_DISPATCH[name] = fn
    if schema is not None:
        shared.TOOLS.append({"name": name, "description": "", "input_schema": schema})


def teardown_function():
    names = {"_par_req", "_par_opt", "_par_schema", "_par_write"}
    for n in names:
        shared.TOOL_DISPATCH.pop(n, None)
    shared.TOOLS[:] = [d for d in shared.TOOLS if d.get("name") not in names]


def _agree(name, inputs):
    loop = _input_rejection(name, inputs)
    ran = _rejected_by_execute_tool(name, inputs)
    assert loop is ran, f"{name}({inputs}): loop says rejected={loop}, execute_tool rejects={ran}"


def test_missing_arg_agrees():
    _with_tool("_par_req", lambda code: {"ok": True}, {
        "type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]
    })
    _agree("_par_req", {})


def test_blank_arg_agrees():
    _with_tool("_par_req", lambda code: {"ok": True}, {
        "type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]
    })
    _agree("_par_req", {"code": "   "})


def test_blank_arg_allowed_for_exempt_pair_agrees():
    # write_file content="" is a legitimate empty file, not a truncated arg (#25).
    _with_tool("_par_write", lambda path, content: {"ok": True}, {
        "type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
        "required": ["path", "content"],
    })
    _agree("_par_write", {"path": "a.txt", "content": ""})


def test_schema_violation_agrees():
    _with_tool("_par_schema", lambda n: {"ok": n}, {
        "type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]
    })
    _agree("_par_schema", {"n": "not-an-int"})


def test_unknown_tool_agrees():
    # Both treat an unknown tool as "not rejected here": execute_tool returns "Unknown tool", not a
    # missing-arg rejection, and the loop must not suppress the indicator on a name it cannot check.
    _agree("_par_no_such_tool", {})


def test_valid_call_agrees():
    _with_tool("_par_req", lambda code: {"ok": True}, {
        "type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]
    })
    _agree("_par_req", {"code": "print(1)"})


def test_missing_required_args_is_the_shared_rule():
    # The helper itself is what both callers use; pin a couple of its answers.
    _with_tool("_par_req", lambda code, version=1: {"ok": True})
    assert missing_required_args("_par_req", {}) == ["code"]
    assert missing_required_args("_par_req", {"code": "x"}) == []
    assert missing_required_args("_par_req", {"code": ""}) == ["code"]
