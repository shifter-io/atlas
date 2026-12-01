"""`atlas overlap show|mode|set` and the overlap commands of the phase's other modules (operator).

`show` prints the mode in force, the groups and any problem. `mode estimated|counted` and
`set --file limits.json` check the new value and print the change; they write only with
`--apply`. A refused value exits 2 and changes nothing.

The modules `reference`, `detect` and `preview` of this package may add commands: each exposes
`COMMANDS = {name: (add_arguments, run)}`, and a module that does not exist yet has none.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

from . import estimate

# The modules whose commands are registered, by the commands each is expected to give.
MODULES = {"reference": ("reference", "backtest"), "detect": ("detect",), "preview": ("preview",)}


def _commands() -> dict:
    """Each command of the modules that exist, by name: (add_arguments, run)."""
    found = {}
    for module in MODULES:
        name = f"{__package__}.{module}"
        try:
            found |= importlib.import_module(name).COMMANDS
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise
    return found


def register(commands) -> None:
    parser = commands.add_parser("overlap", help="Overlap estimate for limited networks (operator)")
    actions = parser.add_subparsers(dest="overlap_action", required=True)
    show = actions.add_parser("show", help="Print the mode, the limit groups and any problem")
    mode = actions.add_parser("mode", help="Serve estimated or counted shares")
    mode.add_argument("value", choices=estimate.MODES)
    limits = actions.add_parser("set", help="Replace the limit groups from a JSON file")
    limits.add_argument("--file", type=Path, required=True, help='{"version": 1, "groups": []}')
    for action in (mode, limits):
        action.add_argument("--apply", action="store_true", help="Write it (default: only print)")
    for action in (show, mode, limits):
        action.add_argument("--database-file", type=Path, required=True)
    for name, (add_arguments, _) in _commands().items():
        extra = actions.add_parser(name)
        add_arguments(extra)


def _show(conn, args) -> dict:
    settings = estimate.read(conn)
    return {"mode": settings.mode, "groups": list(settings.groups), "problem": settings.problem}


def _mode(conn, args) -> dict:
    before = estimate.read(conn).mode
    written = estimate.write_mode(conn, args.value, apply=args.apply)
    return {"before": before, "after": written[estimate.MODE], "applied": args.apply}


def _set(conn, args) -> dict:
    try:
        document = json.loads(args.file.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise estimate.LimitsError(f"cannot read {args.file.name}: {type(exc).__name__}") from None
    if not isinstance(document, dict) or document.get("version") != estimate.VERSION:
        raise estimate.LimitsError(f"the file needs version {estimate.VERSION}")
    before = list(estimate.read(conn).groups)
    written = estimate.write_limits(conn, document.get("groups"), apply=args.apply)
    after = written[estimate.LIMITS]["groups"]
    return {"before": before, "after": after, "applied": args.apply}


HANDLERS = {"show": _show, "mode": _mode, "set": _set}


def dispatch(args) -> int:
    handler = HANDLERS.get(args.overlap_action)
    if handler is None:
        return _commands()[args.overlap_action][1](args)
    from ..storage import connect

    with connect(args.database_file) as conn:
        report = handler(conn, args)
    print(json.dumps(report, indent=2))
    return 0
