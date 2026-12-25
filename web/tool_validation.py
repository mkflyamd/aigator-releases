"""Validate model-supplied tool inputs against the schema the model was offered."""
from __future__ import annotations

import inspect
import logging

from jsonschema import exceptions as _jx
from jsonschema.validators import validator_for

import shared

_log = logging.getLogger(__name__)
_CACHE: dict[str, tuple[dict, object | None]] = {}
_WARNED: set[str] = set()
_HINT = "Fix the argument named in 'field' so it matches the tool's schema, then call the tool again."

# (tool_name, arg) pairs where an empty string is a legitimate value for a required arg, so it must
# NOT be treated as a truncated/missing arg (#25): writing an empty file, or replacing matched text
# with nothing (deletion).
_EMPTY_OK_REQUIRED = {
    ("write_file", "content"),
    ("edit_file", "new_str"),
    ("update_onenote_page", "content"),
}


def _schema_for(tool_name: str) -> dict | None:
    for d in shared.TOOLS:
        if d.get("name") == tool_name:
            schema = d.get("input_schema")
            return schema if isinstance(schema, dict) else None
    return None


def _validator_for(tool_name: str, schema: dict):
    cached = _CACHE.get(tool_name)
    if cached is not None and cached[0] is schema:
        return cached[1]
    try:
        cls = validator_for(schema)
        cls.check_schema(schema)
        validator = cls(schema)
    except Exception as exc:
        if tool_name not in _WARNED:
            _WARNED.add(tool_name)
            _log.warning("tool_validation: schema for %s is unusable, validation skipped: %s", tool_name, exc)
        validator = None
    _CACHE[tool_name] = (schema, validator)
    return validator


def missing_required_args(tool_name: str, inputs: dict) -> list[str]:
    """Required params for tool_name that this call leaves absent or blank, in the same sense
    execute_tool rejects them: a param is missing when it is not supplied, or is None/"" and is not
    allowed to be empty (_EMPTY_OK_REQUIRED). Returns [] for an unknown tool or a single-dict handler,
    whose arguments are validated by schema instead. Shared by execute_tool (which rejects the call)
    and the agent loop (which skips the running indicator for a call that never runs) so the two never
    drift apart (#25)."""
    fn = shared.TOOL_DISPATCH.get(tool_name)
    if fn is None:
        return []
    params, _accepted, _var_kw, single_dict = shared.handler_arguments(fn)
    if single_dict:
        return []
    required = [
        p.name
        for p in params
        if p.default is inspect.Parameter.empty
        and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        and p.name != "_context_id"
    ]

    def _blank(v) -> bool:
        return v is None or (isinstance(v, str) and v.strip() == "")

    supplied = inputs or {}
    return [
        r
        for r in required
        if r not in supplied or (_blank(supplied[r]) and (tool_name, r) not in _EMPTY_OK_REQUIRED)
    ]


def validate_tool_inputs(tool_name: str, inputs: dict) -> dict | None:
    schema = _schema_for(tool_name)
    if schema is None:
        return None
    validator = _validator_for(tool_name, schema)
    if validator is None:
        return None
    required = set(schema.get("required") or ())
    # A null for an optional field means "not given"; handlers already default it.
    checked = {k: v for k, v in (inputs or {}).items() if v is not None or k in required}
    try:
        error = _jx.best_match(validator.iter_errors(checked))
    except Exception:
        _log.exception("tool_validation: validating %s failed, skipped", tool_name)
        return None
    if error is None:
        return None
    return {
        "error": "invalid_tool_input",
        "tool": tool_name,
        "field": ".".join(str(p) for p in error.absolute_path),
        "reason": error.message[:300],
        "hint": _HINT,
    }
