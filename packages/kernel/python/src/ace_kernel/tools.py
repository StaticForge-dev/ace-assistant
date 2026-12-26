"""Tool registry: a decorator turns a typed function into a tool spec.

Port of Ace 1 ``tools/registry.py`` (decorator → schema, risk at the tool), plus strict argument
validation and fuzzy repair of invented tool names (Ace-1 lesson).
"""

from __future__ import annotations

import difflib
import inspect
import typing
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, get_args, get_origin

from pydantic import TypeAdapter, ValidationError

#: ``None`` = no objection, else ``auto|ask|blocked`` or ``rule:<domain.operation>`` (that policy rule's
#: decision and reason — e.g. a mail reply that turns out to carry a price asks as
#: ``mail.send_binding_offer``).
RiskFor = Callable[[dict[str, Any]], str | None]
#: True only if this exact call is bound to the foreign content that tainted the job (see ``ToolSpec``).
TaintBinding = Callable[[dict[str, Any], Any], bool]


class ArgumentError(ValueError):
    pass


@dataclass(frozen=True)
class ToolSpec:
    name: str
    domain: str
    operation: str
    description: str
    fn: Callable[..., Any]
    params: dict[str, Any]
    mutating: bool
    target: str = "desktop"
    data_class_out: str = "personal"
    idempotent: bool = False
    path_args: tuple[str, ...] = ()
    risk_for: RiskFor | None = None
    #: Provenance source the RESULT carries (e.g. "web" for a page read). The executor adds it to the
    #: context after a successful call, so taint never depends on the caller remembering it (PLAN §12).
    taint_source: str | None = None
    #: Deterministic check ``(args, ctx) -> bool``: the call only answers the content that tainted the job
    #: (a reply to exactly that mail's sender). Counts only for tools listed under ``taint.bound_tools`` in
    #: policy.yaml; a failing or raising check leaves the taint rule in force.
    taint_binding: TaintBinding | None = None
    #: ``args -> reason | None``: arguments that must never be stored or logged (a credential typed into a
    #: memory). Runs before policy, approval and audit; a refused call is logged WITHOUT its arguments.
    screen: Callable[[dict[str, Any]], str | None] | None = None

    @property
    def key(self) -> str:
        """Policy key ``domain.operation``."""
        return f"{self.domain}.{self.operation}"

    @property
    def readonly(self) -> bool:
        return not self.mutating


_PRIMITIVES: dict[Any, str] = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _json_type(annotation: Any) -> dict[str, Any]:
    if annotation in _PRIMITIVES:
        return {"type": _PRIMITIVES[annotation]}
    origin = get_origin(annotation)
    if origin is Literal:
        options = list(get_args(annotation))
        return {"type": _PRIMITIVES.get(type(options[0]), "string"), "enum": options}
    if origin in (list, tuple, set):
        args = get_args(annotation)
        return {"type": "array", "items": _json_type(args[0]) if args else {}}
    if origin is dict:
        return {"type": "object"}
    if origin in (typing.Union, getattr(__import__("types"), "UnionType", None)):
        inner = [a for a in get_args(annotation) if a is not type(None)]
        return _json_type(inner[0]) if len(inner) == 1 else {}
    return {}


def _schema(fn: Callable[..., Any]) -> dict[str, Any]:
    hints = typing.get_type_hints(fn)
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, param in inspect.signature(fn).parameters.items():
        properties[name] = _json_type(hints.get(name, Any))
        if param.default is inspect.Parameter.empty:
            required.append(name)
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def tool(
        self,
        *,
        domain: str,
        mutating: bool,
        operation: str | None = None,
        name: str | None = None,
        target: str = "desktop",
        data_class_out: str = "personal",
        idempotent: bool = False,
        path_args: tuple[str, ...] = (),
        risk_for: RiskFor | None = None,
        taint_source: str | None = None,
        taint_binding: TaintBinding | None = None,
        screen: Callable[[dict[str, Any]], str | None] | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = name or f"{domain}.{fn.__name__}"
            if tool_name in self._tools:
                raise ValueError(f"tool registered twice: {tool_name}")
            doc = (inspect.getdoc(fn) or fn.__name__.replace("_", " ")).split("\n\n")[0]
            self._tools[tool_name] = ToolSpec(
                name=tool_name,
                domain=domain,
                operation=operation or fn.__name__,
                description=" ".join(doc.split()),
                fn=fn,
                params=_schema(fn),
                mutating=mutating,
                target=target,
                data_class_out=data_class_out,
                idempotent=idempotent,
                path_args=path_args,
                risk_for=risk_for,
                taint_source=taint_source,
                taint_binding=taint_binding,
                screen=screen,
            )
            return fn

        return decorate

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def all(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def repair_name(self, name: str) -> str | None:
        """Map an invented/misspelled tool name to a real one — only if the match is unambiguous."""
        if name in self._tools:
            return name
        matches = difflib.get_close_matches(name, list(self._tools), n=2, cutoff=0.85)
        return matches[0] if len(matches) == 1 else None

    def validate_args(self, spec: ToolSpec, args: dict[str, Any]) -> dict[str, Any]:
        """Strict: unknown or missing parameters and wrong types are rejected, nothing is coerced."""
        signature = inspect.signature(spec.fn)
        unknown = set(args) - set(signature.parameters)
        if unknown:
            raise ArgumentError(f"unbekannte Parameter: {', '.join(sorted(unknown))}")
        hints = typing.get_type_hints(spec.fn)
        validated: dict[str, Any] = {}
        for pname, param in signature.parameters.items():
            if pname not in args:
                if param.default is inspect.Parameter.empty:
                    raise ArgumentError(f"Parameter fehlt: {pname}")
                # the default written out: an approval binds what runs, not a later default (20.05)
                validated[pname] = param.default
                continue
            try:
                validated[pname] = TypeAdapter(hints.get(pname, Any)).validate_python(
                    args[pname], strict=True
                )
            except ValidationError as exc:
                raise ArgumentError(f"{pname}: {exc.errors()[0]['msg']}") from None
        return validated
