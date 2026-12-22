"""The page Integrations: what the browser gets, and that the page builds."""
import asyncio
from unittest.mock import patch

import pytest

from codee import admin
from codee import integrations_ui as ui
from codee.lib.mcp_oauth import McpAuthError
from codee_database import custom_mcp_servers as store
from codee_main_context.context import CodeeMainContext


@pytest.fixture
def context(tmp_path):
    context = CodeeMainContext(data_dir=tmp_path)
    with patch.object(ui, "_context", context):
        yield context


def test_the_page_builds():
    assert admin.integrations_page().render()


def test_codee_serves_the_font_itself():
    assert "/InterVariable.woff2" in str(admin.integrations_page())
    assert not any("Inter" in sheet for sheet in admin.app.stylesheets)


def test_rows_have_the_status_and_nothing_secret(context):
    store.add(context, "new", "https://a.example/mcp", store.OAUTH, {})
    store.add(context, "ready", "https://b.example/mcp", store.OAUTH,
              {"access_token": "hidden", "expires_at": 0, "lifetime": 0})
    store.add(context, "failed", "https://b.example/mcp", store.OAUTH,
              {"access_token": "hidden", "renewal_failed": True})
    key = store.add(context, "key", "https://c.example/mcp", store.HEADER,
                    {"header": "X-Key", "value": "hidden"})
    store.set_enabled(context, key, False)
    lost = store.add(context, "lost", "https://c.example/mcp", store.HEADER, {})

    state = ui.IntegrationsState(_reflex_internal_init=True)
    state.load()

    assert [(row.name, row.status, row.header) for row in state.rows] == [
        ("new", ui.SIGN_IN_NEEDED, ""), ("ready", ui.CONNECTED, ""),
        ("failed", ui.SIGN_IN_NEEDED, ""),
        ("key", ui.OFF, "X-Key"), ("lost", ui.SIGN_IN_NEEDED, "")]
    assert "hidden" not in str(state.rows)

    state.open_form(lost)
    assert "name and value again" in state.form_error and not state.keeps_value
    state.open_form(key)
    assert state.form_error == "" and state.keeps_value
    store.set_enabled(context, lost, False)
    state.load()
    assert state.rows[-1].status == ui.OFF


@pytest.mark.parametrize("refused", [True, False])
def test_the_state_never_has_the_header_value(context, refused):
    """Reflex writes the state to a file in plain text."""
    state = ui.IntegrationsState(_reflex_internal_init=True)
    state.open_form(0)
    state.form_name, state.form_url = "docs", "https://a.example/mcp"
    state.form_auth = store.HEADER
    written = []

    async def submit():
        async for _ in state.save({ui.VALUE_FIELD: "typed-key"}):
            written.append(state._serialize())

    with patch.object(ui.custom_mcp, "_list_tools",
                      side_effect=McpAuthError("refused") if refused else None):
        asyncio.run(submit())
    written.append(state._serialize())

    assert not any(b"typed-key" in data for data in written)
    assert state.form_open is refused
    assert [server.secret["value"] for server in store.servers(context)] == (
        [] if refused else ["typed-key"])


def test_typing_the_header_value_sends_no_event():
    def inputs(component):
        if getattr(component, "name", None) is not None:
            yield component
        for child in component.children:
            yield from inputs(child)

    fields = [field for field in inputs(ui._form_dialog())
              if ui.VALUE_FIELD in str(field.name)]
    assert len(fields) == 1
    assert "on_change" not in fields[0].event_triggers
