"""``require_instance``: no Odoo is ever picked for the caller."""

import json
from types import SimpleNamespace

import pytest

from odoo_mcp import server
from odoo_mcp.server_core import AppContext


@pytest.fixture
def configured(tmp_path, monkeypatch):
    for name in ("ODOO_URL", "ODOO_DB", "ODOO_USERNAME", "ODOO_PASSWORD"):
        monkeypatch.delenv(name, raising=False)

    def write(**extra):
        path = tmp_path / "config.json"
        entries = {
            name: {"url": f"https://{name}.example", "db": name, "username": "u", "password": "secret"}
            for name in ("acme", "beta")
        }
        path.write_text(json.dumps({"instances": entries, **extra}))
        monkeypatch.setenv("ODOO_CONFIG_FILE", str(path))

    write(require_instance=True)
    return write


@pytest.fixture
def ctx(monkeypatch):
    """Clients that only remember which Odoo they belong to."""
    monkeypatch.setattr(
        "odoo_mcp.odoo_client.build_odoo_client",
        lambda entry, name: SimpleNamespace(
            db=entry["db"],
            calls=[],
            get_models=lambda: {"model_names": [entry["db"]], "models_details": {}},
        ),
    )
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=AppContext()))


def test_tools_refuse_to_guess(configured, ctx):
    for result in (
        server.list_models(ctx),
        server.preview_write("res.partner", "write", values={"name": "x"}, record_ids=[1]),
    ):
        assert result["success"] is False
        assert "acme" in result["error"] and "beta" in result["error"]
        assert "secret" not in result["error"]


def test_the_named_instance_is_used(configured, ctx):
    result = server.list_models(ctx, instance="beta")
    assert result["success"] is True and "beta" in json.dumps(result)
    preview = server.preview_write(
        "res.partner", "write", values={"name": "x"}, record_ids=[1], instance="beta"
    )
    assert preview["approval"]["instance"] == "beta"
    assert server.list_models(ctx, instance="nope")["success"] is False


def test_listing_shows_no_default(configured):
    listing = server.list_instances()
    assert listing["default"] is None
    assert [entry["is_default"] for entry in listing["instances"]] == [False, False]


def test_default_and_require_instance_exclude_each_other(configured, ctx):
    configured(require_instance=True, default="acme")
    assert "either" in server.list_models(ctx)["error"]
