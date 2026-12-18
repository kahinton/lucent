"""``lucent-cli`` entrypoint: global flags, command registry, and dispatch.

The command surface is discovered from the :mod:`lucent.cli.commands` package:
a module that exposes ``add_parser(subparsers)`` and ``run(args, config)`` is
wired automatically, and a group without a module stays a stub. Discovery is
fail-soft — an import that raises becomes a stub reporting the error and exits
3, so one broken command can never take down the CLI (or the server image that
ships the same console scripts).

:data:`COMMANDS` remains a plain dict and the single source of truth for
dispatch. The parser is built from it on every invocation, so a test or a later
task can install a handler with one ``COMMANDS[name] = ...`` assignment.
Commands receive the parsed namespace and the resolved
:class:`~lucent.cli.config.CliConfig`, and return an exit code (or ``None`` for
success).

This module deliberately does no network I/O and imports no heavy third-party
modules at module scope.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from typing import Any

from lucent import __version__
from lucent.cli import commands as command_modules
from lucent.cli import emit_json, json_envelope
from lucent.cli.config import DEFAULT_HOST, CliConfig, resolve_config
from lucent.cli.errors import CliError

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_NOT_IMPLEMENTED = 3

CommandHandler = Callable[[argparse.Namespace, CliConfig], int | None]

#: Human descriptions for ``--help``. The registry below is the source of
#: truth for what exists; this table only labels the built-in groups.
COMMAND_HELP: dict[str, str] = {
    "chat": "Chat with Lucent in the terminal",
    "memory": "Search, read, and write memories",
    "request": "Inspect and manage requests",
    "task": "Inspect and manage tasks",
    "file": "Browse and download user files",
    "agent": "Inspect agent definitions and active agents",
    "skill": "Inspect skill definitions",
    "workflow": "Manage workflows",
    "schedule": "Manage schedules",
    "remote": "Manage remote execution environments",
    "auth": "Sign in, check status, and sign out",
    "config": "Show and edit CLI configuration",
    "health": "Check server health",
}

UNKNOWN_COMMAND_HELP = "Lucent command"

#: Bridge from :func:`run` to :meth:`_UsageAwareParser.error`. argparse has no
#: config object at parse time, so the flag has to be observed in the raw argv
#: before parsing. ``argv`` is kept for deriving the command name on an error.
_JSON_USAGE: dict[str, Any] = {"active": False, "argv": []}


class _UsageAwareParser(argparse.ArgumentParser):
    """An ArgumentParser that reports usage errors as JSON under ``--json``.

    Every other error path already emits the shared :func:`json_envelope`; a
    parse error (unknown command, missing action, bad flag) must not be the one
    place a ``--json`` caller receives nothing on stdout. Subparsers inherit
    this class because ``add_subparsers`` defaults ``parser_class`` to
    ``type(self)``.
    """

    def error(self, message: str) -> None:
        if not _JSON_USAGE["active"]:
            super().error(message)
            return
        emit_json(
            json_envelope(
                command=_usage_command(self.prog, _JSON_USAGE["argv"]),
                ok=False,
                error={"code": "usage", "message": message},
            )
        )
        self.exit(EXIT_USAGE)


def _usage_command(prog: str, argv: Sequence[str]) -> str:
    """The command a usage error belongs to: from ``prog``, else the argv."""
    parts = prog.split()
    if len(parts) > 1:
        return parts[1]
    for token in argv:
        if not token.startswith("-"):
            return token
    return ""


def _not_implemented(command: str) -> CommandHandler:
    """Build the stub handler a command group starts life with."""

    def handler(args: argparse.Namespace, config: CliConfig) -> int:
        message = (
            f"The '{command}' command group is not implemented yet. "
            "This build ships the command surface, configuration, and dispatch only."
        )
        if config.json_output:
            emit_json(
                json_envelope(
                    command=command,
                    ok=False,
                    error={"code": "not_implemented", "message": message},
                )
            )
        else:
            print(f"lucent-cli: {message}", file=sys.stderr)
        return EXIT_NOT_IMPLEMENTED

    return handler


def _import_failed(command: str, module: str, detail: str) -> CommandHandler:
    """Build the stub handler used when importing a command module raised."""

    def handler(args: argparse.Namespace, config: CliConfig) -> int:
        message = (
            f"The '{command}' command group is unavailable: importing "
            f"'{module}' failed with {detail}."
        )
        if config.json_output:
            emit_json(
                json_envelope(
                    command=command,
                    ok=False,
                    error={"code": "import_error", "message": message},
                )
            )
        else:
            print(f"lucent-cli: {message}", file=sys.stderr)
        return EXIT_NOT_IMPLEMENTED

    return handler


def build_registry() -> tuple[
    dict[str, CommandHandler], dict[str, command_modules.CommandParserFactory]
]:
    """Build the dispatch registry from the command package.

    Returns ``(handlers, parser_factories)``. A module that conforms supplies
    both its handler and its parser factory; a known group without a module (or
    without the convention) keeps the stub handler; a failed import gets a stub
    that reports the import error. Names are processed in sorted order so
    dispatch is deterministic across builds.
    """
    discovered = {item.name: item for item in command_modules.discover_commands()}
    names = set(COMMAND_HELP)
    for name, item in discovered.items():
        if item.conforms or item.error is not None or name in COMMAND_HELP:
            names.add(name)

    handlers: dict[str, CommandHandler] = {}
    factories: dict[str, command_modules.CommandParserFactory] = {}
    for name in sorted(names):
        item = discovered.get(name)
        if item is None:
            handlers[name] = _not_implemented(name)
        elif item.error is not None:
            handlers[name] = _import_failed(name, item.module, item.error)
        elif item.conforms:
            handlers[name] = item.run  # type: ignore[assignment]
            factories[name] = item.add_parser  # type: ignore[assignment]
        else:
            handlers[name] = _not_implemented(name)
    return handlers, factories


#: The command registry. Plain dict on purpose and the single source of truth
#: for dispatch: a test or a later task installs a handler with one assignment.
COMMANDS, _PARSER_FACTORIES = build_registry()


def _add_global_flags(
    parser: argparse.ArgumentParser, *, suppress_defaults: bool
) -> None:
    """Add the global flags, optionally suppressing defaults for subparsers.

    A subparser that defines the same flag would otherwise clobber a value
    parsed before the command name (``lucent-cli --json chat``). Suppressing
    the subparser defaults makes the flag work on either side of the command.
    """
    host_default: Any = argparse.SUPPRESS if suppress_defaults else None
    profile_default: Any = argparse.SUPPRESS if suppress_defaults else None
    local_root_default: Any = argparse.SUPPRESS if suppress_defaults else None
    json_default: Any = argparse.SUPPRESS if suppress_defaults else False
    verbose_default: Any = argparse.SUPPRESS if suppress_defaults else False

    parser.add_argument(
        "--host",
        metavar="URL",
        default=host_default,
        help=f"Lucent base URL (default: {DEFAULT_HOST})",
    )
    parser.add_argument(
        "--profile",
        metavar="NAME",
        default=profile_default,
        help="Configuration profile to use",
    )
    parser.add_argument(
        "--local-root",
        metavar="DIR",
        default=local_root_default,
        help=(
            "Grant the chat client one local directory for tools the server "
            "asks your machine to run (default: no grant, tools unavailable)"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=json_default,
        help="Emit machine-readable JSON instead of human-readable output",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=verbose_default,
        help="Verbose diagnostics on stderr (never includes the API key)",
    )


def _add_version_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )


def _inject_subparser_globals(parser: argparse.ArgumentParser) -> None:
    """Add the global flags to a command group and every nested action parser.

    Command modules build their own parsers and are not handed the flag parent,
    so the flags are added after the fact. ``argparse.SUPPRESS`` defaults keep a
    value parsed before the command name from being clobbered; adding them only
    when absent keeps a module that already declared a flag in control.
    """
    if "--host" not in parser._option_string_actions:
        _add_global_flags(parser, suppress_defaults=True)
    if "--version" not in parser._option_string_actions:
        _add_version_flag(parser)

    subparsers_action = getattr(argparse, "_SubParsersAction", None)
    if subparsers_action is None:  # pragma: no cover - argparse always has it
        return
    for action in parser._actions:
        if isinstance(action, subparsers_action):
            for child in action.choices.values():
                _inject_subparser_globals(child)


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser from the current command registry."""
    parser = _UsageAwareParser(
        prog="lucent-cli",
        description="Terminal client for a Lucent instance.",
    )
    _add_global_flags(parser, suppress_defaults=False)
    _add_version_flag(parser)

    subparsers = parser.add_subparsers(
        dest="command", metavar="COMMAND", title="commands"
    )
    subparser_globals = argparse.ArgumentParser(add_help=False)
    _add_global_flags(subparser_globals, suppress_defaults=True)
    _add_version_flag(subparser_globals)

    for name in COMMANDS:
        factory = _PARSER_FACTORIES.get(name)
        if factory is None:
            subparsers.add_parser(
                name,
                parents=[subparser_globals],
                help=COMMAND_HELP.get(name, UNKNOWN_COMMAND_HELP),
                description=COMMAND_HELP.get(name, UNKNOWN_COMMAND_HELP),
            )
            continue
        group_parser = factory(subparsers)
        _inject_subparser_globals(group_parser)
    return parser


def _report_error(error: CliError, *, command: str, json_mode: bool) -> int:
    if json_mode:
        emit_json(
            json_envelope(
                command=command,
                ok=False,
                error={"code": error.code, "message": str(error)},
            )
        )
    else:
        print(f"lucent-cli: {error}", file=sys.stderr)
    return error.exit_code


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False


def _bare_arguments() -> argparse.Namespace:
    """The namespace the chat command sees for a bare interactive invocation."""
    return argparse.Namespace(
        message=[],
        new=False,
        session=None,
        model=None,
        agent=None,
        tool_approval=None,
        no_color=False,
    )


def _resolve(args: argparse.Namespace, *, command: str) -> CliConfig | int:
    """Resolve the config for *args*, or return a reported error exit code."""
    try:
        return resolve_config(
            host=getattr(args, "host", None),
            profile=getattr(args, "profile", None),
            json_output=bool(getattr(args, "json", False)),
            verbose=bool(getattr(args, "verbose", False)),
        )
    except CliError as exc:
        return _report_error(
            exc, command=command, json_mode=bool(getattr(args, "json", False))
        )


def _report_verbose(config: CliConfig) -> None:
    if config.verbose and not config.json_output:
        print(
            f"lucent-cli: host={config.host} "
            f"profile={config.profile or '-'} config={config.config_path}",
            file=sys.stderr,
        )


def _run_bare(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """Interactive-first: a bare invocation starts the chat REPL.

    ``lucent-cli`` with no subcommand is the conversational entry point. A
    piped or scripted invocation must never start a loop that blocks, so a
    non-TTY stdin keeps the old behavior and prints help with a usage exit — or
    a JSON usage envelope when ``--json`` was requested.
    """
    if not _stdin_is_tty():
        if bool(getattr(args, "json", False)):
            emit_json(
                json_envelope(
                    command="chat",
                    ok=False,
                    error={
                        "code": "usage",
                        "message": "No command given. Run `lucent-cli --help` for usage.",
                    },
                )
            )
            return EXIT_USAGE
        parser.print_help(sys.stderr)
        return EXIT_USAGE
    resolved = _resolve(args, command="chat")
    if isinstance(resolved, int):
        return resolved
    config = resolved

    if not config.api_key:
        message = (
            "No API key is configured. Run `lucent-cli auth login` to sign in "
            "before starting the interactive session."
        )
        if config.json_output:
            emit_json(
                json_envelope(
                    command="chat",
                    ok=False,
                    error={"code": "unauthenticated", "message": message},
                )
            )
        else:
            print(f"lucent-cli: {message}", file=sys.stderr)
        return EXIT_FAILURE

    _report_verbose(config)

    handler = COMMANDS.get("chat")
    if handler is None:  # pragma: no cover - chat is always advertised
        print(
            "lucent-cli: the chat command is unavailable in this build",
            file=sys.stderr,
        )
        return EXIT_NOT_IMPLEMENTED

    bare = _bare_arguments()
    # ``--local-root`` given before the (absent) command is still a grant.
    bare.local_root = getattr(args, "local_root", None)
    try:
        result = handler(bare, config)
    except CliError as exc:
        return _report_error(exc, command="chat", json_mode=config.json_output)
    return EXIT_OK if result is None else int(result)


def run(argv: Sequence[str] | None = None) -> int:
    """Parse *argv* and dispatch to the registered command handler."""
    raw = list(argv) if argv is not None else sys.argv[1:]
    parser = build_parser()
    # Tell the parser whether a usage error should be reported as JSON, and
    # clear it again afterwards so a reused process cannot leak the mode.
    _JSON_USAGE["active"] = "--json" in raw
    _JSON_USAGE["argv"] = raw
    try:
        args = parser.parse_args(raw)
    finally:
        _JSON_USAGE["active"] = False

    if not args.command:
        return _run_bare(parser, args)

    handler = COMMANDS.get(args.command)
    if handler is None:
        print(f"lucent-cli: unknown command {args.command!r}", file=sys.stderr)
        return EXIT_USAGE

    resolved = _resolve(args, command=args.command)
    if isinstance(resolved, int):
        return resolved
    config = resolved

    _report_verbose(config)

    try:
        result = handler(args, config)
    except CliError as exc:
        return _report_error(exc, command=args.command, json_mode=config.json_output)

    return EXIT_OK if result is None else int(result)


def main(argv: Sequence[str] | None = None) -> int:
    """Console-script entry point (``lucent-cli``)."""
    return run(argv)
