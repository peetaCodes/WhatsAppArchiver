from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

from . import __version__
from .decrypt import decrypt_backup
from .export import export_database


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wa-archiver")
    parser.add_argument("--version", action="version", version=f"wa-archiver {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    decrypt = commands.add_parser("decrypt", help="Decrypt a crypt12/14/15 backup locally.")
    decrypt.add_argument("encrypted", type=Path)
    decrypt.add_argument("--key-file", type=Path)
    decrypt.add_argument("--key-stdin", action="store_true",
                         help="Prompt for the 64-hex key without echoing it.")
    decrypt.add_argument("--out", required=True, type=Path)
    decrypt.add_argument("--wadecrypt", default="wadecrypt")

    export = commands.add_parser("export", help="Export messages, media and raw database tables.")
    export.add_argument("database", type=Path)
    export.add_argument("--out", required=True, type=Path, help="Archive directory")
    export.add_argument("--media-dir", type=Path, help="Local WhatsApp Media directory")
    export.add_argument("--timezone", default="Europe/Rome")
    export.add_argument("--chat", help="Optional chat row ID, JID, or exact chat name")
    export.add_argument("--own-phone", default="", help="Your own phone number for outgoing messages")
    export.add_argument("--contacts-file", type=Path, help="CSV with phone_or_jid,custom_name columns")
    export.add_argument("--update", action="store_true", help="Merge into an existing archive")
    export.add_argument("--prune-missing", action="store_true",
                        help="Ask separately before deleting each archived message absent from this source")

    inspect = commands.add_parser("inspect", help="Print table/column inventory without row contents.")
    inspect.add_argument("database", type=Path)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "decrypt":
            if bool(args.key_file) == bool(args.key_stdin):
                raise ValueError("Specify exactly one of --key-file or --key-stdin.")
            key = args.key_file if args.key_file else getpass.getpass("64-character backup key: ")
            result = decrypt_backup(args.encrypted, key, args.out, wadecrypt=args.wadecrypt)
            print(json.dumps(result, indent=2))
            return 0
        if args.command == "export":
            if args.prune_missing and not args.update:
                raise ValueError("--prune-missing requires --update.")
            if args.prune_missing and args.chat:
                raise ValueError("--prune-missing cannot be combined with --chat; export the whole archive scope before pruning.")
            if args.chat and not args.media_dir and not args.update:
                print("WARNING: --chat filters messages, but without --media-dir no media can be linked.", file=sys.stderr)
            result = export_database(
                args.database,
                args.out,
                args.timezone,
                media_dir=args.media_dir,
                update=args.update,
                chat=args.chat,
                own_phone=args.own_phone,
                contacts_file=args.contacts_file,
                prune_missing=args.prune_missing,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "inspect":
            import sqlite3
            db = args.database.resolve()
            connection = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            try:
                tables = connection.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
                report = []
                for name, sql in tables:
                    columns = connection.execute(
                        f'PRAGMA table_info("{name.replace(chr(34), chr(34)*2)}")'
                    ).fetchall()
                    report.append({
                        "table": name,
                        "columns": [
                            {"name": c[1], "type": c[2], "not_null": bool(c[3]),
                             "primary_key_order": c[5]}
                            for c in columns
                        ],
                        "create_sql": sql,
                    })
                print(json.dumps(report, indent=2))
            finally:
                connection.close()
            return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
