"""Opt-in guard on every RPC: never certain models or fields, and writes only if enabled.

Meant for servers whose Odoo credential can do much more than the agent should
(an administrator's API key, for example). It sits in ``OdooClient._execute``,
the one place all tools and resources go through, and is enabled by setting
either variable (comma-separated, ``*`` wildcards):

    ODOO_MCP_BLOCKED_MODELS=ir.config_parameter,hr.payslip*
    ODOO_MCP_BLOCKED_FIELDS=*password*,*secret*

With it on:

- only the ORM read methods listed in ``READ_SIGNATURES`` can be called. With
  ``ODOO_MCP_ENABLE_WRITES=1``, also create, write, unlink, message_post and the
  reviewed side-effect methods, but not on ``ODOO_MCP_READONLY_MODELS``;
- blocked models cannot be read, counted, or reached through a relation;
- blocked fields are removed from results, and cannot be used to filter, sort
  or group either: those reveal a hidden value one guess at a time. They cannot
  be written, also not through the x2many commands of another record.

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
READONLY_MODELS_ENV = "ODOO_MCP_READONLY_MODELS"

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
        readonly_models: tuple[str, ...] = (),
        write_method_allowed: Callable[[str, str], bool] | None = None,
    ) -> None:
        self._models = models
        self._fields = fields
        self._fields_get = fields_get
        self._readonly_models = readonly_models
        self._write_method_allowed = write_method_allowed
        self._relations: dict[str, dict[str, Any]] = {}

    @classmethod
    def from_env(cls, fields_get: Callable[[str], dict[str, Any]]) -> ReadGuard | None:
        models, fields = _patterns(BLOCKED_MODELS_ENV), _patterns(BLOCKED_FIELDS_ENV)
        if not models and not fields:
            return None
        # Imported here: write_policy ends up importing odoo_client.
        from .write_policy import side_effect_method_allowed, writes_enabled

        return cls(
            models,
            fields,
            fields_get,
            _patterns(READONLY_MODELS_ENV),
            side_effect_method_allowed if writes_enabled() else None,
        )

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

    def _check_writable(self, model: str) -> None:
        self._check_model(model)
        if any(fnmatchcase(model.lower(), pattern) for pattern in self._readonly_models):
            raise ReadGuardError(f"Model {model} cannot be changed from this server.")

    def _check_values(self, model: str, values: Any) -> None:
        if not isinstance(values, dict):
            raise ReadGuardError("Unsupported values.")
        for name, value in values.items():
            target = self._check_path(model, name)
            if target is None or not isinstance(value, (list, tuple)):
                continue
            for command in value:
                if isinstance(command, dict):
                    raise ReadGuardError(f"Unsupported value for {name}.")
                code = command[0] if isinstance(command, (list, tuple)) and command else None
                # x2many commands: 0 creates, 1 updates and 2 deletes the other
                # record. Linking changes it too, unless it is a many2many.
                if code in (0, 1, 2) or self._relations[model][name]["type"] != "many2many":
                    self._check_writable(target)
                if code in (0, 1):
                    self._check_values(target, command[2] if len(command) > 2 else None)

    def _check_write(
        self, model: str, method: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> None:
        self._check_writable(model)
        context = kwargs.get("context") or {}
        if any(str(key).startswith("default_") for key in context):
            raise ReadGuardError("Pass default values in the record's values, not in the context.")
        if method in ("create", "write"):
            # create(values or [values, ...]) and write(ids, values)
            position = 0 if method == "create" else 1
            if len(args) != position + 1 or set(kwargs) - {"context"}:
                raise ReadGuardError(f"Unsupported arguments for {method}.")
            records = args[position]
            for values in records if isinstance(records, (list, tuple)) else [records]:
                self._check_values(model, values)

    def check(
        self, model: str, method: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        """Refuse the call, or return its arguments without blocked fields."""
        names = READ_SIGNATURES.get(method)
        if names is None and self._write_method_allowed is not None:
            if method not in ("create", "write", "unlink", "message_post") and (
                not self._write_method_allowed(model, method)
            ):
                raise ReadGuardError(f"Method {model}.{method} is not allowed on this server.")
            self._check_write(model, method, args, kwargs)
            return args, kwargs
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
