"""JSON schemas for strict tool use and structured outputs.

Strict mode accepts a subset of JSON Schema: every object needs ``additionalProperties: false``, and numeric, string-length
and array-size constraints are not supported. We remove those keywords here and keep the full validation on our side
with the pydantic model. Every property is made required; optional inputs must therefore be nullable
(``x: int | None = None``), so the model sends ``null`` instead of leaving the key out."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

# Schema keywords (not property names) that strict mode rejects or that add noise.
_DROP = frozenset(
    {
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
        "uniqueItems",
        "pattern",
        "default",
        "title",
        "examples",
    }
)
# Keywords whose value is a map of NAME -> schema; the names must be kept as they are.
_NAMED = frozenset({"properties", "$defs", "definitions"})


def _clean(node: Any) -> Any:
    if isinstance(node, list):
        return [_clean(x) for x in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in _DROP:
            continue
        if key in _NAMED and isinstance(value, dict):
            out[key] = {name: _clean(sub) for name, sub in value.items()}
        else:
            out[key] = _clean(value)
    if out.get("type") == "object" or "properties" in out:
        props = out.get("properties", {})
        out["properties"] = props
        out["required"] = list(props)
        out["additionalProperties"] = False
    return out


def strict_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The strict-mode JSON schema of a pydantic model (validation side)."""
    cleaned = _clean(model.model_json_schema(mode="validation"))
    if not isinstance(cleaned, dict):  # pragma: no cover - pydantic always returns an object
        raise TypeError("schema must be an object")
    return cleaned
