"""The page Integrations of the admin UI: remote MCP servers for the agents.

The servers and their sign-in are in ``lib.custom_mcp``.
"""
import asyncio
from typing import Any

import reflex as rx
from pydantic import BaseModel

from codee.lib import custom_mcp, mcp_oauth
from codee.lib.mcp_oauth import McpAuthError
from codee_database import custom_mcp_servers as store
from codee_database.custom_mcp_servers import (
    HEADER, NO_AUTH, OAUTH, CustomMcpServer)
from codee_main_context.context import (
    CodeeMainContext, data_dir, project_root)

INTEGRATIONS_ROUTE = "/settings/integrations"

CONNECTED = "Connected"
SIGN_IN_NEEDED = "Sign-in needed"
OFF = "Off"

BORDER = "1px solid var(--codee-border)"
MUTED = "var(--codee-muted)"

_context = CodeeMainContext(data_dir=data_dir())


class McpRow(BaseModel):
    """One server, with nothing secret: this goes to the browser."""

    id: int
    name: str
    url: str
    auth: str
    # The name of the header, empty for the other kinds.
    header: str
    status: str
    sign_in_url: str


def _row(server: CustomMcpServer) -> McpRow:
    status = (OFF if not server.enabled
              else SIGN_IN_NEEDED if server.needs_sign_in else CONNECTED)
    return McpRow(
        id=server.id, name=server.name, url=server.url, auth=server.auth,
        header=(server.secret.get("header", "")
                if server.auth == HEADER else ""),
        status=status, sign_in_url=custom_mcp.START_PATH.format(id=server.id))


class IntegrationsState(rx.State):
    rows: list[McpRow] = []
    loaded: bool = False
    # The server whose test runs now.
    testing: int = 0

    form_open: bool = False
    # The server in the form, 0 for a new one.
    form_id: int = 0
    form_name: str = ""
    form_url: str = ""
    form_auth: str = OAUTH
    form_header: str = ""
    form_value: str = ""
    form_error: str = ""
    saving: bool = False
    # What the look for OAuth at an address found: the address, and the reason
    # if there is no OAuth.
    checking: bool = False
    checked_url: str = ""
    checked_error: str = ""

    delete_id: int = 0
    delete_name: str = ""

    @rx.var
    def checked_host(self) -> str:
        """The host of the address in the form, if Codee looked there."""
        url = self.form_url.strip()
        return mcp_oauth.host_of(url) if url and url == self.checked_url else ""

    @rx.var
    def form_signs_in(self) -> bool:
        """Whether a sign-in follows the save."""
        if self.form_auth != OAUTH:
            return False
        row = self._find(self.form_id)
        return (row is None or row.auth != OAUTH
                or row.url != self.form_url.strip())

    @rx.var
    def keeps_value(self) -> bool:
        """Whether the form can stay without a value: Codee has one."""
        row = self._find(self.form_id)
        return (row is not None and row.auth == HEADER
                and row.url == self.form_url.strip())

    def _find(self, server_id: int) -> McpRow | None:
        return next((row for row in self.rows if row.id == server_id), None)

    @rx.event
    def load(self) -> None:
        self.rows = [_row(server) for server in store.servers(_context)]
        self.loaded = True

    @rx.event
    def open_page(self) -> Any:
        self.form_open = False
        self.delete_id = 0
        self.testing = 0
        self.load()
        params = self.router.url.query_parameters
        outcome, message = params.get("sign_in"), params.get("message", "")
        if not outcome:
            return None
        return [
            rx.toast.success(message) if outcome == "ok"
            else rx.toast.error(message),
            # A reload must not show the message again.
            rx.call_script(
                "history.replaceState(history.state, '', location.pathname)")]

    # --- The form ---

    @rx.event
    def open_form(self, server_id: int) -> None:
        row = self._find(server_id)
        self.form_id = row.id if row else 0
        self.form_name = row.name if row else ""
        self.form_url = row.url if row else ""
        self.form_auth = row.auth if row else OAUTH
        self.form_header = row.header if row and row.header else "Authorization"
        self.form_value = ""
        self.form_error = ""
        self.checked_url = ""
        self.form_open = True

    @rx.event
    def set_form_open(self, is_open: bool) -> None:
        self.form_open = is_open
        self.form_value = ""

    @rx.event
    def set_form_name(self, value: str) -> None:
        self.form_name = value

    @rx.event
    def set_form_url(self, value: str) -> None:
        self.form_url = value

    @rx.event
    def set_form_auth(self, value: str) -> Any:
        self.form_auth = value
        self.form_error = ""
        return IntegrationsState.check_url

    @rx.event
    def set_form_header(self, value: str) -> None:
        self.form_header = value

    @rx.event
    def set_form_value(self, value: str) -> None:
        self.form_value = value

    @rx.event(background=True)
    async def check_url(self) -> None:
        """Say in the form whether the address has OAuth, before the save."""
        async with self:
            url = self.form_url.strip()
            if (not self.form_signs_in or url == self.checked_url
                    or not url.startswith(("http://", "https://"))):
                return
            self.checking = True
        error = await asyncio.to_thread(_oauth_problem, url)
        async with self:
            self.checking = False
            if url == self.form_url.strip():
                self.checked_url, self.checked_error = url, error

    @rx.event
    async def save(self) -> Any:
        if self.saving:
            return
        self.saving, self.form_error = True, ""
        yield
        try:
            signs_in = self.form_signs_in
            server = await asyncio.to_thread(
                custom_mcp.save_server, _context, project_root(),
                self.form_id or None, self.form_name, self.form_url,
                self.form_auth, self.form_header, self.form_value)
        except McpAuthError as exc:
            self.form_error = str(exc)
            return
        finally:
            self.saving = False
        self.form_open = False
        self.form_value = ""
        self.load()
        if signs_in:
            yield rx.redirect(custom_mcp.START_PATH.format(id=server.id),
                              is_external=True)
        else:
            yield rx.toast.success(f"{server.name} is saved")

    # --- The menu of a row ---

    @rx.event
    async def test(self, server_id: int, name: str) -> Any:
        self.testing = server_id
        yield
        try:
            count = await asyncio.to_thread(
                custom_mcp.test_server, _context, server_id)
        except McpAuthError as exc:
            yield rx.toast.error(f"{name}: {exc}")
        else:
            yield rx.toast.success(
                f"{name} works: {count} tool{'' if count == 1 else 's'}")
        self.testing = 0
        # A refused sign-in changes the status.
        self.load()

    @rx.event
    def turn(self, server_id: int, on: bool) -> None:
        store.set_enabled(_context, server_id, on)
        self.load()

    @rx.event
    def ask_delete(self, server_id: int, name: str) -> None:
        self.delete_id, self.delete_name = server_id, name

    @rx.event
    def set_delete_open(self, is_open: bool) -> None:
        if not is_open:
            self.delete_id = 0

    @rx.event
    def delete(self) -> Any:
        custom_mcp.delete_server(_context, self.delete_id)
        self.delete_id = 0
        self.load()
        return rx.toast.success(f"{self.delete_name} is deleted")


def _oauth_problem(url: str) -> str:
    try:
        mcp_oauth.discover(url)
    except McpAuthError as exc:
        return str(exc)
    return ""


# --- The page -----------------------------------------------------------------

def _status(row: McpRow) -> rx.Component:
    return rx.badge(
        rx.box(width="0.45rem", height="0.45rem", border_radius="50%",
               background=rx.cond(row.status == OFF, "transparent",
                                  "currentColor"),
               border="1.5px solid currentColor"),
        row.status, radius="full", variant="soft", white_space="nowrap",
        color_scheme=rx.match(row.status, (CONNECTED, "green"),
                              (SIGN_IN_NEEDED, "orange"), "gray"))


def _menu(row: McpRow) -> rx.Component:
    return rx.menu.root(
        rx.menu.trigger(rx.icon_button(
            rx.icon("ellipsis", size=16), variant="outline",
            color_scheme="gray", loading=IntegrationsState.testing == row.id,
            aria_label=f"Actions for {row.name}")),
        rx.menu.content(
            rx.menu.item("Test connection",
                         on_select=IntegrationsState.test(row.id, row.name)),
            rx.menu.item("Edit",
                         on_select=IntegrationsState.open_form(row.id)),
            rx.cond((row.auth == OAUTH) & (row.status == CONNECTED),
                    rx.menu.item("Sign in again", on_select=rx.redirect(
                        row.sign_in_url, is_external=True))),
            rx.cond(row.status == OFF,
                    rx.menu.item("Turn on", on_select=IntegrationsState.turn(
                        row.id, True)),
                    rx.menu.item("Turn off", on_select=IntegrationsState.turn(
                        row.id, False))),
            rx.menu.separator(),
            rx.menu.item("Delete", color="red",
                         on_select=IntegrationsState.ask_delete(
                             row.id, row.name)),
            align="end"))


def _table_row(row: McpRow) -> rx.Component:
    return rx.table.row(
        rx.table.row_header_cell(row.name, font_weight="600",
                                 white_space="nowrap"),
        rx.table.cell(rx.code(row.url, variant="soft", color_scheme="gray",
                              overflow_wrap="anywhere"), min_width="14rem"),
        rx.table.cell(rx.match(
            row.auth,
            (OAUTH, rx.text("OAuth")),
            (HEADER, rx.text("Header ", rx.code(
                row.header, variant="soft", color_scheme="gray"))),
            rx.text("None"))),
        rx.table.cell(_status(row)),
        rx.table.cell(rx.hstack(
            rx.cond(row.status == SIGN_IN_NEEDED, rx.button(
                "Sign in", on_click=rx.redirect(row.sign_in_url,
                                                is_external=True))),
            _menu(row), spacing="3", justify="end", align="center")),
        align="center")


def _servers() -> rx.Component:
    return rx.box(
        rx.flex(
            rx.box(
                rx.heading("Custom MCP servers", size="4"),
                rx.text("Remote MCP servers (Streamable HTTP). OAuth, API key "
                        "header or no auth.", color=MUTED, font_size="0.82rem",
                        margin_top="0.25rem")),
            rx.button(rx.icon("plus", size=16), "Add MCP server",
                      on_click=IntegrationsState.open_form(0)),
            justify="between", align="center", gap="0.75rem", wrap="wrap"),
        rx.cond(
            IntegrationsState.rows.length() > 0,
            rx.table.root(
                rx.table.header(rx.table.row(
                    *(rx.table.column_header_cell(
                        label, color=MUTED, font_weight="500")
                      for label in ("Name", "URL", "Auth", "Status")),
                    rx.table.column_header_cell(
                        rx.el.span("Actions", class_name="rt-VisuallyHidden",
                                   position="absolute", width="1px",
                                   height="1px", overflow="hidden",
                                   clip_path="inset(50%)")))),
                rx.table.body(rx.foreach(IntegrationsState.rows, _table_row)),
                width="100%", margin_top="1rem"),
            rx.cond(IntegrationsState.loaded, rx.text(
                "No servers yet. Add one, and every agent can use its tools "
                "from its next run.", color=MUTED, margin_top="1.25rem"))),
        padding="1.25rem", background="var(--codee-surface)", border=BORDER,
        width="100%")


def _how_it_works() -> rx.Component:
    steps = (
        ("Add URL", ""),
        ("Codee finds the OAuth server",
         "/.well-known + dynamic client registration"),
        ("You sign in once in the browser", ""),
        ("Codee stores and refreshes tokens", ""),
        ("Each agent run gets the server in its own config",
         "Claude Code, Codex, OpenCode, Copilot"))
    parts: list[rx.Component] = []
    for index, (title, detail) in enumerate(steps):
        if index:
            parts.append(rx.icon("arrow-right", size=16, color=MUTED,
                                 flex_shrink="0", aria_hidden="true"))
        parts.append(rx.box(
            rx.text(title, font_size="0.85rem"),
            *([rx.text(detail, color=MUTED, font_size="0.78rem")]
              if detail else []),
            border=BORDER, border_radius="6px", padding="0.35rem 0.6rem"))
    return rx.box(
        rx.heading("How it works", size="4", margin_bottom="0.75rem"),
        rx.flex(*parts, gap="0.5rem", align="center", wrap="wrap"),
        rx.text("Agents never do the OAuth flow themselves. They get a fresh "
                "token at the start of each run, so it works for task runs "
                "too.", color=MUTED, font_size="0.82rem", margin_top="0.75rem"),
        padding="1.25rem", background="var(--codee-surface)", border=BORDER,
        width="100%")


def _field(label: str, control: rx.Component, note: str = "") -> rx.Component:
    return rx.el.label(
        rx.text(label, *([rx.text.span(" " + note, color=MUTED,
                                       font_weight="400")] if note else []),
                font_weight="600", font_size="0.85rem",
                margin_bottom="0.5rem"),
        control, display="block", width="100%")


def _submit_label() -> rx.Var:
    verb = rx.cond(IntegrationsState.form_id == 0, "Add", "Save")
    return rx.cond(IntegrationsState.form_signs_in, f"{verb} and sign in", verb)


def _oauth_note() -> rx.Component:
    return rx.cond(
        IntegrationsState.checking,
        rx.callout("Looking for OAuth at this address\u2026", icon="search",
                   size="1", color_scheme="gray", width="100%"),
        rx.cond(
            IntegrationsState.checked_host != "",
            rx.cond(
                IntegrationsState.checked_error == "",
                rx.callout(
                    rx.text("OAuth found at ",
                            rx.code(IntegrationsState.checked_host),
                            ". After you click ",
                            rx.text.strong(_submit_label()),
                            ", a new tab opens for sign-in.", as_="span"),
                    icon="circle-check", size="1", width="100%"),
                rx.callout(IntegrationsState.checked_error,
                           icon="circle-alert", size="1", color_scheme="amber",
                           width="100%"))))


def _form_dialog() -> rx.Component:
    state = IntegrationsState
    return rx.dialog.root(
        rx.dialog.content(
            rx.dialog.title(rx.cond(state.form_id == 0, "Add MCP server",
                                    "Edit MCP server")),
            rx.dialog.description(
                "Every agent gets this server while it is on.", color=MUTED,
                font_size="0.85rem"),
            rx.form(
                rx.vstack(
                    _field("Name", rx.input(
                        value=state.form_name, on_change=state.set_form_name,
                        placeholder="trust-tower", max_length=64,
                        auto_focus=True, required=True, width="100%"),
                        "(tool prefix for agents)"),
                    _field("Server URL", rx.input(
                        value=state.form_url, on_change=state.set_form_url,
                        on_blur=state.check_url, type="url", required=True,
                        placeholder="https://example.com/mcp", width="100%")),
                    rx.box(
                        rx.text("Authentication", id="mcp-auth",
                                font_weight="600", font_size="0.85rem",
                                margin_bottom="0.5rem"),
                        rx.radio_group.root(
                            rx.flex(
                                *(rx.el.label(
                                    rx.radio_group.item(value=value), label,
                                    display="flex", align_items="center",
                                    gap="0.4rem", font_size="0.88rem")
                                  for value, label in (
                                      (OAUTH, "OAuth (auto-detect)"),
                                      (HEADER, "Header / API key"),
                                      (NO_AUTH, "None"))),
                                gap="1rem", wrap="wrap"),
                            value=state.form_auth,
                            on_change=state.set_form_auth,
                            aria_labelledby="mcp-auth")),
                    rx.cond(
                        state.form_auth == HEADER,
                        rx.flex(
                            _field("Header", rx.input(
                                value=state.form_header,
                                on_change=state.set_form_header,
                                placeholder="Authorization", width="100%")),
                            _field("Value", rx.input(
                                value=state.form_value,
                                on_change=state.set_form_value,
                                type="password", auto_complete=False,
                                placeholder=rx.cond(
                                    state.keeps_value,
                                    "Leave empty to keep it", "Bearer \u2026"),
                                width="100%")),
                            gap="0.75rem", width="100%",
                            direction=rx.breakpoints(initial="column",
                                                     xs="row"))),
                    rx.cond(state.form_signs_in, _oauth_note()),
                    rx.cond(state.form_error != "", rx.callout(
                        state.form_error, icon="circle-alert", role="alert",
                        color_scheme="red", size="1", width="100%")),
                    rx.hstack(
                        rx.dialog.close(rx.button(
                            "Cancel", type="button", variant="soft",
                            color_scheme="gray")),
                        rx.button(
                            _submit_label(), type="submit",
                            loading=state.saving),
                        spacing="3", justify="end", width="100%"),
                    spacing="4", width="100%"),
                on_submit=lambda _: state.save, margin_top="1rem"),
            max_width="34rem"),
        open=state.form_open, on_open_change=state.set_form_open)


def _delete_dialog() -> rx.Component:
    state = IntegrationsState
    return rx.alert_dialog.root(
        rx.alert_dialog.content(
            rx.alert_dialog.title("Delete ", state.delete_name, "?"),
            rx.alert_dialog.description(
                "Codee deletes the server and its sign-in. Agents do not get "
                "it from their next run."),
            rx.hstack(
                rx.alert_dialog.cancel(rx.button(
                    "Cancel", variant="soft", color_scheme="gray")),
                rx.alert_dialog.action(rx.button(
                    "Delete", color_scheme="red", on_click=state.delete)),
                spacing="3", justify="end", margin_top="1.25rem",
                width="100%"),
            max_width="28rem", overflow_wrap="anywhere"),
        open=state.delete_id != 0, on_open_change=state.set_delete_open)


def integrations_view() -> rx.Component:
    return rx.fragment(
        # The sign-in ends in another tab: show its result on the way back.
        rx.window_event_listener(on_focus=IntegrationsState.load),
        _servers(), _how_it_works(), _form_dialog(), _delete_dialog())
