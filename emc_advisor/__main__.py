"""Command line: ``python -m emc_advisor report BOARD`` ``... serve [BOARD]``, ``... review BOARD``, ``... mcp`` or ``... wait``."""

from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="emc_advisor", description="Local EMC routing advisor for KiCad boards")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("report", help="print ranked findings for a board")
    rp.add_argument("board", help=".kicad_pcb, .kicad_pro or project directory")
    rp.add_argument("--json", action="store_true", help="print the full JSON result")
    rp.add_argument("--all", action="store_true", help="include the notes and the members of merged findings")
    rp.add_argument("--held", action="store_true", help="also print the fix that a finding hides until its premise is confirmed, for a review of the advice")
    sp = sub.add_parser("serve", help="start the local web view")
    sp.add_argument("board", nargs="?", help="board to open on start")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--reload", action="store_true", help="start again by itself when the advisor's own code changes, unless something is queued")
    vp = sub.add_parser("review", help="have an AI review the board; its data goes to Anthropic")
    vp.add_argument("board", help=".kicad_pcb, .kicad_pro or project directory")
    vp.add_argument("--brief", action="store_true", help="only print the brief it would be given; nothing leaves this computer")
    vp.add_argument("--ask", action="append", default=[], metavar="QUESTION", help="with --brief: also answer this question, e.g. 'rail: +3V3'; may be repeated")
    vp.add_argument("--effort", default="", choices=["low", "medium", "high", "xhigh"])
    vp.add_argument("--most-usd", type=float, default=0, help="stop when it has cost this much")
    sub.add_parser("mcp", help="tools for an agent, on top of the running advisor (started by the agent's client, not by hand)")
    wp = sub.add_parser("wait", help="wait for the next significant save, print its changes and end; for an agent to run in the background")
    wp.add_argument("--since", type=int, required=True, help="the number after `next since=` in the last answer")
    wp.add_argument("--at", default="", help="as in the `wait command` of the last answer: what the agent knows")
    wp.add_argument("--timeout", type=float, default=8 * 3600, help="seconds; then it ends without news")
    args = ap.parse_args(argv)

    if args.cmd == "report":
        from . import held
        from .analysis import analyse

        _, res = analyse(args.board)
        if args.json:
            json.dump(res, sys.stdout, indent=1)
            return 0
        b = res["board"]
        print(f"{b['name']}  {len(b['copper_layers'])} layers  {b['counts']}")
        print(f"stackup: {res['stackup']['status']} - {res['stackup']['message']}")
        for w in res["warnings"]:
            print(f"{w['severity']}: {w['message']}\n    do: {w['action']}")
        print(f"cable connectors (assumed): {', '.join(res['cable_connectors']) or 'none'}")
        print(f"timings: {res['timings']}")
        for e in res["errors"]:
            print(f"!! {e['check']}: {e['error']}\n{e['trace']}")
        shown = [f for f in res["findings"] if args.all or not f["folded"]]
        for i, f in enumerate(shown, 1):
            fold = f" (note: {f['list_reason']})" if f["folded"] else ""
            print(f"\n{i:2d}. [{f['check']}] score {f['score']:.3f}{fold}  {f['title'] if args.all else f['group']['title']}")
            size = f["extra"].get("not_measured") if f["metric_value"] >= 99.0 else None  # 99 stands for "none found" and is no distance
            print(f"    {f['metric_name']}: {size or f'{f['metric_value']} {f['metric_unit']}'}  sev {f['severity']:.2f} conf {f['confidence']:.2f}")
            print(f"    {f['explanation']}")
            print(f"    fix: {f['fix']}")
            if args.held and (hidden := held.line(f)):
                print(hidden)
        if empty := res["lists"]["empty"]:
            print(f"\n{empty['text']}.")
            for c in empty["not_checked"]:
                print(f"    not fully checked: {c['name']} ({c['status']}): {'; '.join(c['why'])}")
            print(f"    {empty['caveat']}")
        if (n := res["lists"]["notes"])["count"] and not args.all:
            print(f"\n{n['count']} notes ({', '.join(f'{t['count']} {t['title']}' for t in n['by_type'])}); --all to show them")
        return 0

    if args.cmd == "review":
        from .cli_review import main as review

        return review(args)

    if args.cmd == "serve":
        from .server import run

        run(args.board, host=args.host, port=args.port, reload=args.reload)
        return 0

    if args.cmd in ("mcp", "wait"):
        try:
            from .mcp import serve, wait
        except ModuleNotFoundError as e:
            print(f"{e}. The agent tools need the optional extra: pip install 'emc-advisor[mcp]'", file=sys.stderr)
            return 1
        if args.cmd == "wait":
            return wait(args.since, args.at, args.timeout)
        serve()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
