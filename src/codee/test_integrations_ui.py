"""The page Integrations: what the browser gets, and that the page builds."""
from unittest.mock import patch

import pytest

from codee import admin
from codee import integrations_ui as ui
from codee_database import custom_mcp_servers as store
from codee_main_context.context import CodeeMainContext


@pytest.fixture
def context(tmp_path):
    context = CodeeMainContext(data_dir=tmp_path)
    with patch.object(ui, "_context", context):
        yield context


def test_the_page_builds():
    assert admin.integrations_page().render()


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
