"""Opt-in guard on every RPC: reading only, and never certain models or fields.

Meant for servers whose Odoo credential can do much more than the agent should
(an administrator's API key, for example). It sits in ``OdooClient._execute``,
the one place all tools and resources go through, and is enabled by setting
either variable (comma-separated, ``*`` wildcards):

    ODOO_MCP_BLOCKED_MODELS=ir.config_parameter,hr.payslip*
    ODOO_MCP_BLOCKED_FIELDS=*password*,*secret*

With it on:

- only the ORM read methods listed in ``READ_SIGNATURES`` can be called;
- blocked models cannot be read, counted, or reached through a relation;
- blocked fields are removed from results, and cannot be used to filter, sort
  or group either: those reveal a hidden value one guess at a time.

Anything the guard cannot interpret is refused. It does not look inside text:
a password written in a note is still readable.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from fnmatch import fnmatchcase
from typing import Any

BLOCKED_MODELS_ENV = "ODOO_MCP_BLOCKED_MODELS"
BLOCKED_FIELDS_ENV = "ODOO_MCP_BLOCKED_FIELDS"

# Allowed methods and the names of their positional arguments.
READ_SIGNATURES: dict[str, tuple[str, ...]] = {
    "search": ("domain", "offset", "limit", "order"),
    "search_count": ("domain", "limit"),
    "search_read": ("domain", "fields", "offset", "limit", "order"),
    "read": ("ids", "fields", "load"),
    "read_group": ("domain", "fields", "groupby", "offset", "limit", "orderby", "lazy"),
    "formatted_read_group": (
        "domain",
        "groupby",
        "aggregates",
        "having",
        "offset",
        "limit",
        "order",
    ),
    "name_search": ("name", "args", "operator", "limit"),
    "fields_get": ("allfields", "attributes"),
    "check_access_rights": ("operation", "raise_exception"),
    "context_get": (),
}
_SUBDOMAIN_OPERATORS = {"any", "not any", "any!", "not any!"}


class ReadGuardError(ValueError):
    """The call is outside what this server may read."""


def _patterns(name: str) -> tuple[str, ...]:
    return tuple(p.strip().lower() for p in os.environ.get(name, "").split(",") if p.strip())


def _as_list(value: Any) -> list[Any]:
    if not value:
        return []
    return [value] if isinstance(value, str) else list(value)


class ReadGuard:
    def __init__(
        self,
        models: tuple[str, ...],
        fields: tuple[str, ...],
        fields_get: Callable[[str], dict[str, Any]],
    ) -> None:
        self._models = models
        self._fields = fields
        self._fields_get = fields_get
        self._relations: dict[str, dict[str, Any]] = {}

    @classmethod
    def from_env(cls, fields_get: Callable[[str], dict[str, Any]]) -> ReadGuard | None:
        models, fields = _patterns(BLOCKED_MODELS_ENV), _patterns(BLOCKED_FIELDS_ENV)
        return cls(models, fields, fields_get) if models or fields else None

    def _field_blocked(self, name: str) -> bool:
        return any(fnmatchcase(name.lower(), pattern) for pattern in self._fields)

    def _check_model(self, model: str) -> None:
        if any(fnmatchcase(model.lower(), pattern) for pattern in self._models):
            raise ReadGuardError(f"Model {model} is not available on this server.")

    def _check_path(self, model: str, path: Any) -> str | None:
        """Check ``field`` or ``relation.field``; return the model it leads to."""
        if not isinstance(path, str) or not path:
            raise ReadGuardError("Unsupported field reference.")
        target: str | None = model
        for name in path.split("."):
            if target is None:
                raise ReadGuardError(f"Cannot verify the field path {path!r}.")
            if self._field_blocked(name):
                raise ReadGuardError(f"Field {name} is not available on this server.")
            if target not in self._relations:
                self._relations[target] = self._fields_get(target)
            definition = self._relations[target].get(name) or {}
            if definition.get("type") in ("date", "datetime"):
                return None  # what follows, if anything, is a date part
            target = definition.get("relation") or None
            if target is not None:
                self._check_model(target)
        return target

    def _check_domain(self, model: str, domain: Any) -> None:
        if not domain:
            return
        if not isinstance(domain, (list, tuple)):
            raise ReadGuardError("Unsupported search domain.")
        for term in domain:
            if isinstance(term, str) and term in ("&", "|", "!"):
                continue
            if not isinstance(term, (list, tuple)) or len(term) != 3:
                raise ReadGuardError("Unsupported search domain.")
            path, operator, value = term
            if path in (0, 1) and operator == "=":
                continue  # Odoo's always-true / always-false terms
            target = self._check_path(model, path)
            if str(operator).lower() in _SUBDOMAIN_OPERATORS:
                if target is None:
                    raise ReadGuardError(f"Cannot verify the condition on {path!r}.")
                self._check_domain(target, value)

    def check(
        self, model: str, method: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        """Refuse the call, or return its arguments without blocked fields."""
        names = READ_SIGNATURES.get(method)
        if names is None or len(args) > len(names):
            raise ReadGuardError(f"Method {method} is not available: this server only reads.")
        self._check_model(model)
        call = {**dict(zip(names, args)), **kwargs}
        if call.get("having"):
            raise ReadGuardError("'having' is not available on this server.")
        self._check_domain(model, call.get("domain"))
        self._check_domain(model, call.get("args"))
        for name in ("order", "orderby"):
            for term in str(call.get(name) or "").split(","):
                if term.strip():
                    self._check_path(model, term.split()[0].split(":")[0])
        grouped = _as_list(call.get("groupby")) + _as_list(call.get("aggregates"))
        if method == "read_group":
            grouped += _as_list(call.get("fields"))
        for spec in grouped:
            # "amount:sum", "date:month" or "alias:sum(amount)"
            for part in str(spec).replace("(", ":").replace(")", "").split(":"):
                if self._field_blocked(part):
                    raise ReadGuardError(f"Field {part} is not available on this server.")
            if spec != "__count":
                self._check_path(model, str(spec).split(":")[0])
        if method in ("read", "search_read") and call.get("fields"):
            kept = [name for name in call["fields"] if not self._field_blocked(str(name))]
            # An empty list would mean "every field" to Odoo.
            replacement = kept or ["id"]
            if "fields" in kwargs:
                kwargs = {**kwargs, "fields": replacement}
            else:
                position = names.index("fields")
                args = (*args[:position], replacement, *args[position + 1 :])
        return args, kwargs

    def redact(self, method: str, result: Any) -> Any:
        """Drop blocked fields that Odoo returned without being asked for them."""
        if method not in ("read", "search_read", "read_group", "formatted_read_group"):
            return result
        if not isinstance(result, list):
            return result
        return [
            {key: value for key, value in row.items() if not self._field_blocked(key)}
            if isinstance(row, dict)
            else row
            for row in result
        ]
