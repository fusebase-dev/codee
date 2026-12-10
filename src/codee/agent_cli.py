"""``codee-agent``: the entry point a fresh machine starts from.

Named after the distribution rather than after what it does, so that
``uvx codee-agent init`` works without anything being installed first — uvx
resolves the package and runs the console script that shares its name. The
subcommands are where the verbs live.
"""
import argparse
import sqlite3
import sys
from pathlib import Path

from codee.admin_service import (
    DEFAULT_ADMIN_PORT, SIGN_IN_LINK_PATH, public_base_url)
from codee.init_cli import confirm_overwrite, scaffold, warn_missing_unzip
from codee.lib.plugins import (
    SignInNotLoadedError, active_sign_in_plugin, load_plugins)
from codee import setup_wizard
from codee_database import ui_sessions
from codee_main_context.context import (
    CodeeMainContext, SettingsError, data_dir, read_settings)

LINK_SECONDS = 10 * 60
# The user of a session that a link opens. MCP and the Chrome panel have the same
# name for a person without an email.
LINK_USER = "local"


def _parse_arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="codee-agent",
        description="Set up and run a Codee project.")
    subcommands = parser.add_subparsers(dest="command", required=True)

    init = subcommands.add_parser(
        "init",
        help="create a Codee project here and configure it",
        description="Create a Codee project in the current directory, then "
                    "ask which coding agent and tasks provider to use.")
    init.add_argument(
        "--port", type=int, default=DEFAULT_ADMIN_PORT,
        help="port the admin UI is started on when a provider has to finish "
             f"its setup in the browser (default: {DEFAULT_ADMIN_PORT})")
    init.add_argument(
        "--scaffold-only", action="store_true",
        help="write the project files and skip every question")

    link = subcommands.add_parser(
        "sign-in-link",
        help="print a link that opens Codee UI when nobody can sign in",
        description="Print a link that opens Codee UI without a sign-in. It works "
                    "one time, for 10 minutes. Run this in the project folder of "
                    "Codee. The address comes from CODEE_ADMIN_BASE_URL, in the "
                    "environment or in .env.")
    link.add_argument(
        "--port", type=int, default=DEFAULT_ADMIN_PORT,
        help="port of Codee UI on localhost, if CODEE_ADMIN_BASE_URL is not set "
             f"(default: {DEFAULT_ADMIN_PORT})")
    return parser.parse_args(argv)


def init(arguments: argparse.Namespace) -> int:
    destination = Path.cwd()
    if not confirm_overwrite(destination):
        print("codee-agent init: cancelled")
        return 1

    warn_missing_unzip()
    setup_wizard.heading("Codee project")
    setup_wizard.wrapped(str(destination))
    setup_wizard.line()
    setup_wizard.wrapped("Created " + ", ".join(scaffold(destination)))

    # Every question below needs someone to answer it. Piped into or run from a
    # script, the scaffolding is still worth doing on its own, so that half
    # succeeds and the user is told where the other half lives.
    if arguments.scaffold_only or not sys.stdin.isatty():
        setup_wizard.describe_manual_setup(arguments.port)
        return 0

    return setup_wizard.run(destination, arguments.port)


def sign_in_link(arguments: argparse.Namespace) -> int:
    directory = data_dir()
    # AdminService makes this folder, so it is not used here: in a wrong folder
    # the command must not make files.
    if not directory.is_dir():
        print(f"There is no Codee project in {Path.cwd()}. Run this command in the "
              "project folder of Codee.", file=sys.stderr)
        return 1
    address = public_base_url() or f"http://localhost:{arguments.port}"
    try:
        if active_sign_in_plugin(load_plugins(), read_settings(directory)) is None:
            print(f"Codee does not ask for a sign-in. Open {address}.")
            return 0
        token = ui_sessions.create(CodeeMainContext(directory), LINK_USER,
                                   LINK_SECONDS, ui_sessions.LINK)
    except (SettingsError, SignInNotLoadedError) as error:
        print(error, file=sys.stderr)
        return 1
    except sqlite3.Error as error:
        print(f"Codee cannot use its database: {error}", file=sys.stderr)
        return 1
    print("Open this link in your browser:\n\n"
          f"{address}{SIGN_IN_LINK_PATH}?token={token}\n\n"
          "It works one time, for 10 minutes, and opens Codee for 1 hour. "
          "Do not send it to other people.")
    return 0


def main() -> int:
    arguments = _parse_arguments(sys.argv[1:])
    if arguments.command == "init":
        try:
            return init(arguments)
        except (KeyboardInterrupt, EOFError):
            print("\ncodee-agent init: cancelled")
            return 130
    if arguments.command == "sign-in-link":
        return sign_in_link(arguments)
    return 1


if __name__ == "__main__":
    sys.exit(main())
