"""The model select of the admin UI, for the settings pages and the chat."""
from typing import Any

import reflex as rx
from pydantic import BaseModel


class ModelOption(BaseModel):
    """One entry in the skill editor's model picker: code plus friendly name.

    ``efforts`` are the reasoning effort levels the model takes, empty when it
    has none, and ``default_effort`` the one it runs at when the skill sets
    none, empty when the agent doesn't say. ``effort_label`` names levels that
    aren't a reasoning effort (Copilot Auto's tiers), empty otherwise.
    ``context_tiers`` are ``[value, label]`` pairs for the context windows the
    model offers, the default first, and empty when there is no choice.
    """

    id: str
    name: str
    efforts: list[str] = []
    default_effort: str = ""
    effort_label: str = ""
    context_tiers: list[list[str]] = []


def model_menu_item(button: rx.Component) -> rx.Component:
    """Make a picker row dismiss the popover while staying clickable end to end.

    ``rx.popover.close`` wraps any child carrying an ``on_click`` in a Flex of
    its own, and that wrapper hugs its content — so a full-width button inside
    it is still only clickable across the text. The width has to be restated at
    every level to give the row a full-width hit area.
    """
    return rx.popover.close(rx.flex(button, width="100%"), width="100%")


def _model_option_row(option: ModelOption, choose_model: Any) -> rx.Component:
    """One row of the model picker: friendly name left, model code right."""
    return model_menu_item(
        rx.button(
            # No spacer between the two: pinning the code to the right edge ran
            # it under the scroll bar.
            rx.hstack(rx.text(option.name, font_size="0.85rem"),
                      rx.code(option.id, font_size="0.72rem",
                              color_scheme="gray"),
                      align="center", spacing="2", width="100%"),
            variant="ghost", color_scheme="gray", width="100%",
            justify_content="start", padding="0.45rem 0.6rem",
            on_click=choose_model(option.id)))


def model_select(*, label: Any, query: Any, set_query: Any, custom_query: Any,
                 choose: Any, options: Any, loading: Any,
                 default_label: str = "Agent default", width: str = "100%",
                 trigger: rx.Component | None = None,
                 **root_props: Any) -> rx.Component:
    """Searchable model select that also accepts a model code typed by hand.

    The agent's own catalog is only a convenience: anything typed here is used
    verbatim, so a model the agent gained after the list was built still works.
    ``trigger`` replaces the normal button.
    """
    return rx.popover.root(
        rx.popover.trigger(
            trigger or rx.button(
                rx.hstack(rx.text(label), rx.spacer(),
                          rx.icon("chevrons-up-down", size=14),
                          align="center", width="100%"),
                variant="surface", color_scheme="gray", width=width,
                type="button")),
        rx.popover.content(
            rx.vstack(
                rx.input(placeholder="Search models, or type a model code",
                         value=query, on_change=set_query,
                         auto_focus=True, width="100%"),
                rx.cond(
                    custom_query != "",
                    model_menu_item(
                        rx.button(
                            rx.hstack(rx.icon("plus", size=14),
                                      rx.text("Use "), rx.code(custom_query),
                                      align="center", spacing="2"),
                            variant="soft", width="100%",
                            justify_content="start",
                            padding="0.45rem 0.6rem",
                            on_click=choose(custom_query)))),
                rx.scroll_area(
                    rx.vstack(
                        model_menu_item(
                            rx.button(
                                default_label, variant="ghost",
                                color_scheme="gray", width="100%",
                                justify_content="start",
                                padding="0.45rem 0.6rem",
                                on_click=choose(""))),
                        rx.foreach(
                            options,
                            lambda option: _model_option_row(option, choose)),
                        rx.cond(
                            loading,
                            rx.text("Loading models from the coding agent…",
                                    color="var(--codee-muted)",
                                    font_size="0.8rem",
                                    padding="0.5rem")),
                        spacing="1", width="100%"),
                    type="auto", scrollbars="vertical",
                    max_height="15rem", width="100%"),
                spacing="2", width="100%"),
            width="24rem", max_width="calc(100vw - 3rem)"),
        **root_props,
    )
