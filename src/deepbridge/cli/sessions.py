#!/usr/bin/env python
"""
Inspect and manage the Claude Code -> DeepSeek session mappings that power resume.

`claude --resume` continues an existing DeepSeek chat because Claude Code reuses its
session id across restarts and the proxy persists `session id -> (ds_session_id,
parent_message_id)`. This CLI makes that state operable: see what is bound, back it up,
move it between machines, and drop a mapping whose DeepSeek chat has gone bad.

Works directly against data/conversations.db, so it does NOT require the proxy to be
running (useful when the proxy is wedged and you want a clean slate).

Reached through the CLI:
    deepbridge sessions list [--all]
    deepbridge sessions show <session-id>
    deepbridge sessions forget <session-id>
    deepbridge sessions export [path]
    deepbridge sessions import <path>
    deepbridge sessions prune [--days N]
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.proxy.store import ConversationStore

# This file lives at src/deepbridge/cli/, so the project root is four levels up.
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
_DB = os.environ.get("DEEPBRIDGE_DB") or os.path.join(_ROOT, "data", "conversations.db")


def _age(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s"
    if seconds < 3600:
        return f"{int(seconds / 60)}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _norm(key: str) -> list:
    """A user may pass the bare session id or the stored `cid:` form."""
    return [key] if key.startswith("cid:") else [f"cid:{key}", key]


def cmd_list(store, args):
    recs = sorted(store.load_all().values(), key=lambda r: r.last_used, reverse=True)
    if not recs:
        print("no session mappings stored")
        return 0
    now = time.time()
    shown = recs if args.all else recs[:25]
    print(f"{'CLAUDE SESSION':38}  {'DEEPSEEK CHAT':38}  {'PARENT':>6}  {'TURNS':>5}  IDLE")
    for r in shown:
        key = r.key[4:] if r.key.startswith("cid:") else r.key
        print(f"{key[:38]:38}  {(r.ds_session_id or '-')[:38]:38}  "
              f"{str(r.parent_message_id or '-'):>6}  {len(r.sent_signatures):>5}  "
              f"{_age(now - r.last_used)}")
    if len(recs) > len(shown):
        print(f"\n... {len(recs) - len(shown)} more (use --all)")
    print(f"\ntotal: {len(recs)}")
    return 0


def cmd_show(store, args):
    all_recs = store.load_all()
    for k in _norm(args.session_id):
        rec = all_recs.get(k)
        if rec:
            print(f"claude session : {k[4:] if k.startswith('cid:') else k}")
            print(f"deepseek chat  : {rec.ds_session_id}")
            print(f"parent msg id  : {rec.parent_message_id}")
            print(f"turns sent     : {len(rec.sent_signatures)}")
            print(f"last used      : {time.ctime(rec.last_used)} "
                  f"({_age(time.time() - rec.last_used)} ago)")
            return 0
    print(f"no mapping for {args.session_id}", file=sys.stderr)
    return 1


def cmd_forget(store, args):
    keys = [k for k in _norm(args.session_id) if k in store.load_all()]
    if not keys:
        print(f"no mapping for {args.session_id}", file=sys.stderr)
        return 1
    store.delete(keys)
    print(f"forgot {keys} — its next request will start a fresh DeepSeek chat")
    return 0


def cmd_export(store, args):
    path = args.path or os.path.join(os.path.dirname(_DB), "conversations.export.json")
    n = store.export_json(path)
    print(f"exported {n} mapping(s) -> {path}")
    return 0


def cmd_import(store, args):
    if not os.path.exists(args.path):
        print(f"no such file: {args.path}", file=sys.stderr)
        return 1
    n = store.import_json(args.path)
    print(f"imported {n} mapping(s) from {args.path}")
    return 0


def cmd_prune(store, args):
    removed = store.prune(args.days * 86400)
    print(f"pruned {removed} mapping(s) idle more than {args.days} day(s)")
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("list", help="list session mappings (newest first)")
    pl.add_argument("--all", action="store_true", help="show every row, not just 25")
    pl.set_defaults(fn=cmd_list)

    ps = sub.add_parser("show", help="details for one session")
    ps.add_argument("session_id")
    ps.set_defaults(fn=cmd_show)

    pf = sub.add_parser("forget", help="drop a mapping (next request opens a fresh chat)")
    pf.add_argument("session_id")
    pf.set_defaults(fn=cmd_forget)

    pe = sub.add_parser("export", help="write all mappings to JSON")
    pe.add_argument("path", nargs="?")
    pe.set_defaults(fn=cmd_export)

    pi = sub.add_parser("import", help="load mappings from a JSON export")
    pi.add_argument("path")
    pi.set_defaults(fn=cmd_import)

    pp = sub.add_parser("prune", help="delete mappings idle longer than N days")
    pp.add_argument("--days", type=int, default=30)
    pp.set_defaults(fn=cmd_prune)

    args = p.parse_args()
    store = ConversationStore(_DB)
    try:
        return args.fn(store, args)
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
