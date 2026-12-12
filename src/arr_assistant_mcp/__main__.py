"""Run the server, check the configured services or record one local snapshot."""

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence

from arr_assistant_mcp import __version__


async def _inspect(snapshot: bool) -> int:
    from arr_assistant_mcp import main as server
    from arr_assistant_mcp.client import ArrError

    try:
        server.load_config_from_env()
        if snapshot:
            result = await server.record_snapshot()
            print(result.model_dump_json(indent=2))
            return int(not result.recorded or bool(result.errors or result.truncated))
        report = await server.test_config()
    except (ValueError, ArrError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    # CLI output can end up in a shared terminal or log. Do not print URLs or paths.
    services = {
        key.removesuffix("_connectivity"): value
        for key, value in report.items()
        if key.endswith("_connectivity")
    }
    print(
        json.dumps(
            {
                "version": __version__,
                "read_only": report["read_only"],
                "confirm_adds": report["confirm_adds"],
                "history_enabled": report["history_enabled"],
                "services": services,
            },
            indent=2,
        )
    )
    statuses = services.values()
    return int("connected" not in statuses or "error" in statuses)


def cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="arr-assistant-mcp",
        description="Run Arr Assistant using environment settings. Defaults to MCP over stdio.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--check",
        action="store_true",
        help="check service connectivity, print a JSON summary and exit",
    )
    actions.add_argument(
        "--snapshot",
        action="store_true",
        help="record one local Arr snapshot and exit (requires ARR_MCP_STATE_DIR)",
    )
    args = parser.parse_args(argv)
    if args.check or args.snapshot:
        return asyncio.run(_inspect(args.snapshot))

    from arr_assistant_mcp.main import main

    main()
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
