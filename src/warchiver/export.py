from __future__ import annotations

import csv
import json
import re
import sqlite3
from pathlib import Path
from typing import Any


def quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def table_names(connection: sqlite3.Connection) -> list[str]:
    return [
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def write_csv(path: Path, headers: list[str], rows) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream, dialect="excel", lineterminator="\n")
        writer.writerow(headers)
        for row in rows:
            writer.writerow(row)
            count += 1
    return count


def export_all_tables(connection: sqlite3.Connection, output: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    raw_dir = output / "RawTables"
    for table in table_names(connection):
        columns = [
            row[1] for row in connection.execute(
                f"PRAGMA table_info({quote_identifier(table)})"
            )
        ]
        cursor = connection.execute(f"SELECT * FROM {quote_identifier(table)}")
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", table)
        counts[table] = write_csv(raw_dir / f"{safe_name}.csv", columns, cursor)
    return counts


def _find_column(columns: list[str], candidates: tuple[str, ...]) -> str | None:
    lookup = {column.casefold(): column for column in columns}
    for candidate in candidates:
        if candidate.casefold() in lookup:
            return lookup[candidate.casefold()]
    return None


def export_canonical_messages(
    connection: sqlite3.Connection, output: Path, timezone_name: str
) -> dict[str, Any]:
    """
    Best-effort normalized export for recognizable legacy/current message tables.
    RawTables always contains every source table and is the lossless fallback.
    """
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    tables = table_names(connection)
    message_table = next(
        (name for name in ("message", "messages") if name in tables), None
    )
    if message_table is None:
        return {"status": "not_found", "reason": "No message/messages table found."}

    columns = [
        row[1] for row in connection.execute(
            f"PRAGMA table_info({quote_identifier(message_table)})"
        )
    ]
    mapping = {
        "source_row_id": ("_id", "id", "message_row_id", "row_id"),
        "chat_id": ("chat_row_id", "chat_id", "jid_row_id", "key_remote_jid"),
        "sender_id": ("sender_jid_row_id", "sender_jid", "remote_resource", "participant"),
        "from_me": ("from_me", "key_from_me"),
        "timestamp": ("timestamp", "message_timestamp", "sent_timestamp"),
        "text": ("text_data", "data", "text", "message_text"),
        "message_type": ("message_type", "media_wa_type", "type"),
        "status": ("status", "message_status"),
    }
    selected = {
        output_name: _find_column(columns, candidates)
        for output_name, candidates in mapping.items()
    }
    timestamp_col = selected["timestamp"]
    if not timestamp_col:
        return {
            "status": "unsupported",
            "table": message_table,
            "reason": "Recognized message table, but no known timestamp column.",
            "columns": columns,
        }

    rows = connection.execute(f"SELECT * FROM {quote_identifier(message_table)}")
    output_rows = []
    local_zone = ZoneInfo(timezone_name)
    for row in rows:
        record = dict(zip(columns, row))
        raw_timestamp = record.get(timestamp_col)
        utc_iso = local_iso = None
        if isinstance(raw_timestamp, (int, float)):
            # WhatsApp Android message timestamps are commonly milliseconds.
            # Heuristic is recorded by the exporter; raw value is always retained.
            seconds = raw_timestamp / 1000 if abs(raw_timestamp) >= 100_000_000_000 else raw_timestamp
            instant = datetime.fromtimestamp(seconds, tz=timezone.utc)
            utc_iso = instant.isoformat().replace("+00:00", "Z")
            local_iso = instant.astimezone(local_zone).isoformat()
        elif isinstance(raw_timestamp, str):
            utc_iso = raw_timestamp
        output_rows.append([
            record.get(selected["source_row_id"]) if selected["source_row_id"] else None,
            record.get(selected["chat_id"]) if selected["chat_id"] else None,
            record.get(selected["sender_id"]) if selected["sender_id"] else None,
            record.get(selected["from_me"]) if selected["from_me"] else None,
            raw_timestamp,
            utc_iso,
            local_iso,
            record.get(selected["message_type"]) if selected["message_type"] else None,
            record.get(selected["text"]) if selected["text"] else None,
            record.get(selected["status"]) if selected["status"] else None,
        ])

    headers = [
        "source_row_id", "chat_id", "sender_id", "from_me",
        "timestamp_source", "timestamp_utc", "timestamp_local",
        "message_type", "text", "status",
    ]
    count = write_csv(output / "messages.csv", headers, output_rows)
    return {
        "status": "best_effort",
        "table": message_table,
        "rows_exported": count,
        "column_mapping": selected,
        "timestamp_note": (
            "Numeric timestamps >= 100 billion were interpreted as Unix milliseconds; "
            "smaller numeric values as Unix seconds. Verify against the source schema."
        ),
    }


def export_database(database: Path, output: Path, timezone_name: str = "Europe/Rome") -> dict[str, Any]:
    database = database.resolve()
    output.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    connection.row_factory = None
    try:
        integrity = connection.execute("PRAGMA quick_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise RuntimeError(f"SQLite quick_check failed: {integrity!r}")
        raw_counts = export_all_tables(connection, output)
        canonical = export_canonical_messages(connection, output, timezone_name)
        report = {
            "source_database": str(database),
            "sqlite_integrity": integrity[0],
            "timezone": timezone_name,
            "raw_tables": raw_counts,
            "canonical_messages": canonical,
            "limitations": [
                "RawTables exports every source table without discarding unknown fields.",
                "messages.csv is a best-effort generic mapping, not yet a version-certified semantic parser.",
                "Reactions, quoted replies, media, calls, polls, events and locations remain available in RawTables until a schema-specific adapter is validated.",
                "No rows are silently inferred from absent tables or columns."
            ],
        }
        (output / "export_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return report
    finally:
        connection.close()
