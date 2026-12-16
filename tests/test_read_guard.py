"""The read guard, exercised through OdooClient's single RPC entry point."""

import pytest

from odoo_mcp.odoo_client import OdooClient
from odoo_mcp.read_guard import ReadGuardError

FIELDS = {
    "res.partner": {
        "name": {"type": "char"},
        "create_date": {"type": "datetime"},
        "signup_token": {"type": "char"},
        "user_id": {"type": "many2one", "relation": "res.users"},
        "employee_ids": {"type": "one2many", "relation": "hr.employee"},
        "user_ids": {"type": "one2many", "relation": "res.users"},
        "child_ids": {"type": "one2many", "relation": "res.partner"},
        "follower_ids": {"type": "many2many", "relation": "res.users"},
        "amount": {"type": "float"},
        "properties": {"type": "properties"},
    },
    "res.users": {"login": {"type": "char"}, "partner_id": {"type": "many2one", "relation": "res.partner"}},
    "hr.employee": {
        "name": {"type": "char"},
        "slip_ids": {"type": "one2many", "relation": "hr.payslip"},
    },
}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ODOO_MCP_BLOCKED_MODELS", "ir.config_parameter, hr.payslip*")
    monkeypatch.setenv("ODOO_MCP_BLOCKED_FIELDS", "*token*,*password*")
    calls = []

    class Models:
        def execute_kw(self, db, uid, password, model, method, args, kwargs):
            if method == "fields_get":
                return FIELDS.get(model, {})
            calls.append((model, method, args, kwargs))
            if method == "search_count":
                return 3
            return [{"id": 1, "name": "A", "signup_token": "leak"}]

    monkeypatch.setattr(OdooClient, "_connect", lambda self: None)
    client = OdooClient("https://odoo.example", "db", "admin", "key")
    client.uid, client._models, client.calls = 2, Models(), calls
    return client


@pytest.mark.parametrize(
    "method", ["write", "create", "unlink", "message_post", "action_confirm", "export_data", "web_read"]
)
def test_only_orm_reads_reach_odoo(client, method):
    with pytest.raises(ReadGuardError):
        client.execute_method("res.partner", method, [1])
    assert client.calls == []


@pytest.mark.parametrize("model", ["ir.config_parameter", "hr.payslip", "hr.payslip.line"])
@pytest.mark.parametrize("method", ["search_read", "search_count", "read", "fields_get", "name_search"])
def test_blocked_models_are_out_of_reach(client, model, method):
    with pytest.raises(ReadGuardError):
        client.execute_method(model, method)
    assert client.calls == []


@pytest.mark.parametrize(
    "domain",
    [
        [["signup_token", "=like", "a%"]],
        ["|", ["name", "=", "x"], ("signup_token", "!=", False)],
        [["user_id.partner_id.signup_token", "=like", "a%"]],
        [["user_id", "any", [["partner_id", "ANY", [["signup_token", "=like", "a%"]]]]]],
        [["employee_ids.slip_ids.net_wage", ">", 2000]],
        [["employee_ids.slip_ids", "ilike", "march"]],
        [["employee_ids", "any", [["slip_ids", "!=", False]]]],
        [["properties.anything", "=", 1]],
        [["unknown.field", "=", 1]],
        [[["name", "=", "nested"]]],
        "name = 1",
    ],
)
def test_filters_cannot_reveal_blocked_values(client, domain):
    for method in ("search_read", "search_count", "search"):
        with pytest.raises(ReadGuardError):
            client.execute_method("res.partner", method, domain)
        with pytest.raises(ReadGuardError):
            client.execute_method("res.partner", method, domain=domain)
    with pytest.raises(ReadGuardError):
        client.execute_method("res.partner", "name_search", "x", domain)
    assert client.calls == []


@pytest.mark.parametrize(
    "method, kwargs",
    [
        ("search_read", {"order": "name, signup_token desc"}),
        ("search_read", {"order": "user_id.partner_id.signup_token"}),
        ("read_group", {"groupby": ["signup_token"], "fields": ["amount:sum"]}),
        ("read_group", {"groupby": "name", "fields": ["x:max(signup_token)"]}),
        ("read_group", {"groupby": ["name"], "orderby": "signup_token"}),
        ("formatted_read_group", {"groupby": ["name"], "aggregates": ["signup_token:max"]}),
        ("formatted_read_group", {"groupby": ["name"], "having": [["signup_token:max", ">", "a"]]}),
    ],
)
def test_sorting_and_grouping_cannot_reveal_them_either(client, method, kwargs):
    with pytest.raises(ReadGuardError):
        client.execute_method("res.partner", method, [], **kwargs)
    assert client.calls == []


def test_blocked_fields_are_not_requested_nor_returned(client):
    rows = client.search_read("res.partner", [], fields=["name", "signup_token"])
    assert rows == [{"id": 1, "name": "A"}]
    assert client.calls[-1][3]["fields"] == ["name"]
    client.read_records("res.partner", [1], fields=["signup_token"])
    assert client.calls[-1][3]["fields"] == ["id"]
    assert client.read_records("res.partner", [1]) == [{"id": 1, "name": "A"}]


def test_ordinary_reads_still_work(client):
    domain = ["&", ["user_id.login", "=", "ana"], ["create_date", ">", "2026-01-01"], [1, "=", 1]]
    assert client.execute_method("res.partner", "search_count", domain) == 3
    client.search_read("res.partner", domain, order="create_date desc, name", limit=5)
    client.execute_method(
        "res.partner", "read_group", domain=domain, fields=["amount:sum"], groupby=["create_date:month"]
    )
    assert len(client.calls) == 3


@pytest.fixture
def writer(client, monkeypatch):
    monkeypatch.setenv("ODOO_MCP_ENABLE_WRITES", "1")
    monkeypatch.setenv("ODOO_MCP_READONLY_MODELS", "res.users*,ir.actions.*")
    monkeypatch.setenv("ODOO_MCP_ALLOWED_SIDE_EFFECT_METHODS", "res.partner.action_ok,hr.payslip.action_ok")
    writer = OdooClient("https://odoo.example", "db", "admin", "key")
    writer.uid, writer._models, writer.calls = 2, client._models, client.calls
    return writer


@pytest.mark.parametrize(
    "method, args",
    [
        ("create", [{"name": "B", "child_ids": [(0, 0, {"name": "C"})]}]),
        ("create", [[{"name": "B"}, {"name": "C"}]]),
        ("write", [[1], {"follower_ids": [(4, 2), (6, 0, [2])], "user_id": 2}]),
        ("unlink", [[1]]),
        ("message_post", [[1]]),
        ("action_ok", [[1]]),
        ("read", [[1], ["name"]]),
    ],
)
def test_enabled_writes_reach_odoo(writer, method, args):
    writer.execute_method("res.partner", method, *args)
    assert writer.calls[-1][:2] == ("res.partner", method)


@pytest.mark.parametrize(
    "model, method, args, kwargs",
    [
        ("res.users", "write", [[2], {"login": "x"}], {}),
        ("res.users", "unlink", [[2]], {}),
        ("ir.actions.server", "create", [{"name": "x"}], {}),
        ("ir.config_parameter", "create", [{"key": "x"}], {}),
        ("hr.payslip", "action_ok", [[1]], {}),
        ("res.partner", "action_other", [[1]], {}),
        ("res.partner", "get_secrets", [[1]], {}),
        ("res.partner", "export_data", [[1], ["signup_token"]], {}),
        ("res.partner", "write", [[1], {"signup_token": "x"}], {}),
        ("res.partner", "create", [[{"name": "ok"}, {"signup_token": "x"}]], {}),
        ("res.partner", "create", [], {"vals_list": [{"signup_token": "x"}]}),
        ("res.partner", "write", [[1], {"user_ids": [(1, 2, {"login": "x"})]}], {}),
        ("res.partner", "write", [[1], {"user_ids": [(4, 2)]}], {}),
        ("res.partner", "write", [[1], {"user_ids": [2]}], {}),
        ("res.partner", "write", [[1], {"follower_ids": [(1, 2, {"login": "x"})]}], {}),
        ("res.partner", "write", [[1], {"child_ids": [(1, 2, {"user_ids": [(2, 2)]})]}], {}),
        ("res.partner", "write", [[1], {"child_ids": [(1, 2, {"signup_token": "x"})]}], {}),
        ("res.partner", "write", [[1], {"child_ids": [{"signup_token": "x"}]}], {}),
        ("res.partner", "create", [{"name": "B"}], {"context": {"default_signup_token": "x"}}),
    ],
)
def test_writes_cannot_reach_protected_data(writer, model, method, args, kwargs):
    with pytest.raises(ReadGuardError):
        writer.execute_method(model, method, *args, **kwargs)
    assert writer.calls == []


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("ODOO_MCP_BLOCKED_MODELS", raising=False)
    monkeypatch.delenv("ODOO_MCP_BLOCKED_FIELDS", raising=False)
    monkeypatch.setattr(OdooClient, "_connect", lambda self: None)
    assert OdooClient("https://odoo.example", "db", "admin", "key")._guard is None
