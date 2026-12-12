from __future__ import annotations

import base64
import csv
import hashlib
import json
import mimetypes
import re
import shutil
import sqlite3
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo


MESSAGE_HEADERS = [
    "message_uid", "chat_id", "chat_jid", "chat_name",
    "sender_phone", "sender_name", "from_me",
    "timestamp_utc", "timestamp_local", "timestamp_source",
    "message_type", "text", "status", "is_view_once", "view_once_placeholder",
    "reply_to_message_uid", "reply_to_text", "reactions_json",
    "media_paths", "media_metadata_json", "message_extras_json",
    "source_table", "source_row_id", "archive_status",
]
MEDIA_HEADERS = [
    "source_relative_path", "archive_path", "media_type", "mime_type",
    "file_size", "sha256", "duplicate_content", "message_uids_json",
]
AUDIT_HEADERS = [
    "change_utc", "entity_type", "entity_id", "field_name",
    "original_value_json", "new_value_json", "action", "source_database_sha256",
]


def quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def table_names(connection: sqlite3.Connection) -> list[str]:
    return [
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def _columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [
        row[1] for row in connection.execute(
            f"PRAGMA table_info({quote_identifier(table)})"
        )
    ]


def _column(columns: Iterable[str], *candidates: str) -> str | None:
    lookup = {name.casefold(): name for name in columns}
    for candidate in candidates:
        found = lookup.get(candidate.casefold())
        if found is not None:
            return found
    return None


def _json_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"__blob_base64__": base64.b64encode(value).decode("ascii")}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _csv_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return _json_dump(_json_value(value))
    if isinstance(value, (dict, list, tuple)):
        return _json_dump(value)
    return value


def write_csv(path: Path, headers: list[str], rows: Iterable[Iterable[Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream, dialect="excel", lineterminator="\n")
        writer.writerow(headers)
        for row in rows:
            writer.writerow([_csv_value(value) for value in row])
            count += 1
    return count


def _write_dict_csv(path: Path, headers: list[str], rows: Iterable[dict[str, Any]]) -> int:
    return write_csv(path, headers, ([row.get(header, "") for header in headers] for row in rows))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _database_sha256(path: Path) -> str:
    return sha256_file(path)


def _safe_name(value: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return name[:120] or "unnamed"


def _phone_from_jid(jid: str | None) -> str:
    if not jid:
        return ""
    value = str(jid).strip()
    if "@" in value:
        user, server = value.split("@", 1)
        if server.casefold() in {"s.whatsapp.net", "c.us", "hosted", "whatsapp.net"}:
            return user if re.fullmatch(r"\+?[0-9.()-]+", user) else ""
        # LID and group IDs are not phone numbers; preserve the JID in chat_jid instead.
        return ""
    cleaned = re.sub(r"[\s().-]", "", value)
    return cleaned if re.fullmatch(r"\+?[0-9]{5,20}", cleaned) else ""




def _parse_bool(value: Any) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    normal = str(value).strip().casefold()
    if normal in {"1", "true", "yes", "y", "on"}:
        return True
    if normal in {"0", "false", "no", "n", "off"}:
        return False
    return None

def _normalise_phone(value: str) -> str:
    value = value.strip()
    return re.sub(r"[^0-9]", "", value)


def _load_contacts(path: Path) -> dict[str, str]:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.writer(stream)
            writer.writerow(["phone_or_jid", "custom_name"])
    contacts: dict[str, str] = {}
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames:
            return contacts
        key_column = _column(reader.fieldnames, "phone_or_jid", "phone", "jid", "number")
        name_column = _column(reader.fieldnames, "custom_name", "name", "tag")
        if not key_column or not name_column:
            raise ValueError(
                f"Contacts file must contain phone_or_jid (or phone) and custom_name columns: {path}"
            )
        for row in reader:
            key = (row.get(key_column) or "").strip()
            name = (row.get(name_column) or "").strip()
            if key and name:
                contacts[key.casefold()] = name
                contacts[_normalise_phone(key)] = name
    return contacts


def _custom_name(phone: str, jid: str, contacts: dict[str, str]) -> str:
    return contacts.get(jid.casefold(), "") or contacts.get(phone, "") or contacts.get(
        _normalise_phone(phone), ""
    )


def _timestamp_values(value: Any, timezone_name: str) -> tuple[str, str]:
    if value is None or value == "":
        return "", ""
    instant = None
    if isinstance(value, (int, float)):
        numeric = float(value)
        # Android msgstore timestamps documented for current schema are milliseconds.
        if abs(numeric) >= 100_000_000_000:
            numeric /= 1000.0
        try:
            instant = datetime.fromtimestamp(numeric, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return "", str(value)
    elif isinstance(value, str):
        raw = value.strip()
        try:
            instant = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=timezone.utc)
            instant = instant.astimezone(timezone.utc)
        except ValueError:
            return "", raw
    if instant is None:
        return "", str(value)
    utc_text = instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    local_text = instant.astimezone(ZoneInfo(timezone_name)).isoformat(timespec="milliseconds")
    return utc_text, local_text


def _jid_map(connection: sqlite3.Connection, tables: list[str]) -> dict[str, str]:
    jid_table = next((name for name in tables if name.casefold() == "jid"), None)
    if not jid_table:
        return {}
    cols = _columns(connection, jid_table)
    id_col = _column(cols, "_id", "id")
    raw_col = _column(cols, "raw_string", "jid", "address")
    user_col = _column(cols, "user", "user_id")
    server_col = _column(cols, "server", "domain")
    if not id_col:
        return {}
    result: dict[str, str] = {}
    for row in connection.execute(f"SELECT * FROM {quote_identifier(jid_table)}"):
        item = dict(zip(cols, row))
        raw = item.get(raw_col) if raw_col else None
        if not raw and user_col:
            raw = str(item.get(user_col) or "")
            if server_col and item.get(server_col):
                raw += "@" + str(item[server_col])
        if raw:
            result[str(item[id_col])] = str(raw)
    return result


def _chat_map(connection: sqlite3.Connection, tables: list[str], jids: dict[str, str]) -> dict[str, dict[str, str]]:
    chat_table = next((name for name in tables if name.casefold() == "chat"), None)
    if not chat_table:
        return {}
    cols = _columns(connection, chat_table)
    id_col = _column(cols, "_id", "id", "chat_row_id")
    jid_col = _column(cols, "jid_row_id", "jid_id")
    name_col = _column(cols, "subject", "name", "display_name", "chat_name")
    if not id_col:
        return {}
    result: dict[str, dict[str, str]] = {}
    for row in connection.execute(f"SELECT * FROM {quote_identifier(chat_table)}"):
        item = dict(zip(cols, row))
        chat_id = str(item[id_col])
        jid = jids.get(str(item.get(jid_col)), "") if jid_col else ""
        name = str(item.get(name_col) or "") if name_col else ""
        result[chat_id] = {"jid": jid, "name": name or jid}
    return result


def _table_rows(connection: sqlite3.Connection, table: str) -> tuple[list[str], list[dict[str, Any]]]:
    cols = _columns(connection, table)
    rows = [dict(zip(cols, row)) for row in connection.execute(f"SELECT * FROM {quote_identifier(table)}")]
    return cols, rows


def _message_schema(connection: sqlite3.Connection, tables: list[str]) -> tuple[str | None, list[str], dict[str, str | None]]:
    table = next((name for name in tables if name.casefold() == "message"), None)
    if not table:
        table = next((name for name in tables if name.casefold() == "messages"), None)
    if not table:
        return None, [], {}
    cols = _columns(connection, table)
    mapping = {
        "id": _column(cols, "_id", "id", "message_row_id", "row_id"),
        "chat_id": _column(cols, "chat_row_id", "chat_id", "thread_id"),
        "sender_id": _column(cols, "sender_jid_row_id", "sender_jid", "remote_resource", "participant"),
        "from_me": _column(cols, "from_me", "key_from_me"),
        "timestamp": _column(cols, "timestamp", "message_timestamp", "sent_timestamp"),
        "text": _column(cols, "text_data", "data", "text", "message_text"),
        "type": _column(cols, "message_type", "media_wa_type", "type"),
        "status": _column(cols, "status", "message_status"),
        "chat_jid": _column(cols, "key_remote_jid", "remote_jid", "chat_jid", "jid"),
        "key_id": _column(cols, "key_id", "stanza_id", "message_key", "key_remote_id"),
        "view_once": _column(cols, "view_once", "is_view_once", "media_is_view_once", "is_view_once_media"),
    }
    return table, cols, mapping


def _message_identity(chat_id: str, source_id: str, row: dict[str, Any]) -> str:
    if source_id and source_id != "None":
        seed = f"{chat_id}\x1f{source_id}"
    else:
        seed = _json_dump({
            "chat": chat_id,
            "key": row.get("key_id", ""),
            "timestamp": row.get("timestamp_source", ""),
            "sender": row.get("sender_phone", ""),
            "text": row.get("text", ""),
            "type": row.get("message_type", ""),
        })
    return hashlib.sha256(seed.encode("utf-8", errors="replace")).hexdigest()


def _media_type(source_path: str, mime_type: str = "") -> str:
    path_lower = source_path.casefold().replace("\\", "/")
    parts = set(PurePosixPath(path_lower).parts)
    suffix = PurePosixPath(path_lower).suffix
    if "whatsapp stickers" in parts or "stickers" in parts or "sticker" in path_lower:
        return "stickers"
    if "whatsapp voice notes" in parts or "voice notes" in path_lower:
        return "audio"
    if "whatsapp images" in parts:
        return "images"
    if "whatsapp video" in parts or "whatsapp videos" in parts:
        return "videos"
    if "whatsapp audio" in parts:
        return "audio"
    if "whatsapp documents" in parts:
        return "documents"
    guessed = mime_type or mimetypes.guess_type(source_path)[0] or ""
    if guessed.startswith("image/"):
        return "images"
    if guessed.startswith("video/"):
        return "videos"
    if guessed.startswith("audio/"):
        return "audio"
    if guessed in {"application/pdf", "application/msword"} or suffix in {".pdf", ".doc", ".docx", ".odt", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".zip"}:
        return "documents"
    if suffix == ".webp" and ("sticker" in path_lower):
        return "stickers"
    return "other"


def _normalise_media_reference(value: Any) -> str:
    if value is None:
        return ""
    raw = str(value).strip().replace("\\", "/")
    raw = re.sub(r"^[A-Za-z]:", "", raw)
    while raw.startswith("/"):
        raw = raw[1:]
    return str(PurePosixPath(raw)) if raw else ""


def _discover_media_references(
    connection: sqlite3.Connection, tables: list[str], message_table: str | None,
    message_ids: dict[str, str],
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Return message UID -> attachment refs and references that could not be tied to a message."""
    refs_by_message: dict[str, list[dict[str, Any]]] = defaultdict(list)
    detached: list[dict[str, Any]] = []
    path_candidates = (
        "file_path", "media_path", "local_path", "file_name", "filename",
        "media_name", "path", "file_path_relative", "original_path",
    )
    mime_candidates = ("mime_type", "mimetype", "content_type", "media_mime_type")
    size_candidates = ("file_size", "media_size", "size", "file_length")

    for table in tables:
        cols = _columns(connection, table)
        path_col = _column(cols, *path_candidates)
        if not path_col:
            # Some versions keep attachment references on the message row.
            if table != message_table:
                continue
            path_col = _column(cols, *path_candidates)
        if not path_col:
            continue
        lower_table = table.casefold()
        if table != message_table and not any(token in lower_table for token in ("media", "attachment", "file")):
            continue
        fk_col = _column(cols, "message_row_id", "message_id", "message_rowid", "parent_message_row_id")
        id_col = _column(cols, "_id", "id")
        mime_col = _column(cols, *mime_candidates)
        size_col = _column(cols, *size_candidates)
        name_col = _column(cols, "media_name", "file_name", "filename", "display_name")
        key_col = _column(cols, "media_hash", "file_hash", "hash", "file_sha256")
        for row in connection.execute(f"SELECT * FROM {quote_identifier(table)}"):
            record = dict(zip(cols, row))
            raw_path = record.get(path_col)
            raw_name = record.get(name_col) if name_col else ""
            ref_value = raw_path or raw_name
            if not ref_value:
                continue
            if table == message_table:
                source_id = str(record.get(_column(cols, "_id", "id", "message_row_id", "row_id")) or "")
            elif fk_col:
                source_id = str(record.get(fk_col) or "")
            else:
                source_id = ""
            uid = message_ids.get(source_id, "")
            attachment = {
                "source_table": table,
                "source_row_id": str(record.get(id_col) or "") if id_col else "",
                "reference": _normalise_media_reference(ref_value),
                "media_name": str(raw_name or ""),
                "mime_type": str(record.get(mime_col) or "") if mime_col else "",
                "file_size": record.get(size_col) if size_col else "",
                "media_hash_source": str(record.get(key_col) or "") if key_col else "",
            }
            if uid:
                refs_by_message[uid].append(attachment)
            else:
                detached.append(attachment)
    return refs_by_message, detached


def _scan_media(media_dir: Path) -> list[dict[str, Any]]:
    if not media_dir.is_dir():
        raise NotADirectoryError(media_dir)
    files: list[dict[str, Any]] = []
    root = media_dir.resolve()
    for path in sorted(media_dir.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
        except (OSError, ValueError):
            continue
        rel = path.relative_to(media_dir).as_posix()
        mime = mimetypes.guess_type(path.name)[0] or ""
        files.append({
            "path": path,
            "relative_path": rel,
            "mime_type": mime,
            "media_type": _media_type(rel, mime),
            "file_size": path.stat().st_size,
        })
    return files


def _find_media_file(reference: str, files: list[dict[str, Any]], by_rel: dict[str, dict[str, Any]], by_name: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    if not reference:
        return None
    normal = _normalise_media_reference(reference).casefold()
    direct = by_rel.get(normal)
    if direct:
        return direct
    # Database paths sometimes include the Android storage prefix; suffix matching handles that.
    candidates = [
        item for rel, item in by_rel.items()
        if normal.endswith("/" + rel) or rel.endswith("/" + normal)
    ]
    if len(candidates) == 1:
        return candidates[0]
    basename = PurePosixPath(normal).name.casefold()
    by_basename = by_name.get(basename, [])
    if len(by_basename) == 1:
        return by_basename[0]
    return None


def _copy_media(files: list[dict[str, Any]], output: Path, database_media_refs: dict[str, list[dict[str, Any]]], selected_message_uids: set[str] | None) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    by_rel = {item["relative_path"].casefold(): item for item in files}
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in files:
        by_name[Path(item["relative_path"]).name.casefold()].append(item)

    chosen_files: dict[str, dict[str, Any]] = {}
    unresolved: list[dict[str, Any]] = []
    message_to_file_refs: dict[str, list[dict[str, Any]]] = defaultdict(list)

    if selected_message_uids is None:
        for item in files:
            chosen_files[item["relative_path"].casefold()] = item
    else:
        for uid in selected_message_uids:
            for attachment in database_media_refs.get(uid, []):
                found = _find_media_file(attachment["reference"], files, by_rel, by_name)
                if found is None:
                    unresolved.append({"message_uid": uid, **attachment})
                    continue
                chosen_files[found["relative_path"].casefold()] = found
                message_to_file_refs[uid].append(found)

    # For all-chat exports link all discoverable refs; for a chat filter the file set was selected above.
    if selected_message_uids is None:
        for uid, attachments in database_media_refs.items():
            for attachment in attachments:
                found = _find_media_file(attachment["reference"], files, by_rel, by_name)
                if found:
                    message_to_file_refs[uid].append(found)
                else:
                    unresolved.append({"message_uid": uid, **attachment})

    # Seed the content index from files already present in the archive. This is
    # essential for update runs: a newly downloaded sticker may have a different
    # source filename but identical bytes to a sticker archived months earlier.
    archive_for_hash: dict[str, str] = {}
    manifest: list[dict[str, Any]] = []
    source_to_archive: dict[str, dict[str, Any]] = {}
    output_media = output / "Media"
    output_media.mkdir(parents=True, exist_ok=True)
    for archived_file in sorted(output_media.rglob("*")):
        if archived_file.is_file() and not archived_file.is_symlink():
            digest = sha256_file(archived_file)
            archive_for_hash.setdefault(digest, archived_file.relative_to(output).as_posix())

    for item in sorted(chosen_files.values(), key=lambda value: value["relative_path"].casefold()):
        digest = sha256_file(item["path"])
        kind = item["media_type"]
        original_name = Path(item["relative_path"]).name
        archive_rel = archive_for_hash.get(digest)
        duplicate = bool(archive_rel)
        if not archive_rel:
            safe_name = _safe_name(original_name)
            archive_rel = f"Media/{kind}/{digest}_{safe_name}"
            target = output / archive_rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if sha256_file(target) != digest:
                    raise RuntimeError(f"Content-addressed media path collision: {target}")
                duplicate = True
            else:
                with tempfile.NamedTemporaryFile(prefix=".wa-copy-", dir=target.parent, delete=False) as temp:
                    temp_path = Path(temp.name)
                try:
                    shutil.copy2(item["path"], temp_path)
                    if sha256_file(temp_path) != digest:
                        raise RuntimeError(f"Media changed while being copied: {item['path']}")
                    temp_path.replace(target)
                finally:
                    temp_path.unlink(missing_ok=True)
            archive_for_hash[digest] = archive_rel
        manifest.append({
            "source_relative_path": item["relative_path"],
            "archive_path": archive_rel,
            "media_type": kind,
            "mime_type": item["mime_type"],
            "file_size": item["file_size"],
            "sha256": digest,
            "duplicate_content": "yes" if duplicate else "no",
            "message_uids_json": _json_dump([
                uid for uid, refs in message_to_file_refs.items()
                if any(ref["relative_path"].casefold() == item["relative_path"].casefold() for ref in refs)
            ]),
        })
        source_to_archive[item["relative_path"].casefold()] = {
            "archive_path": archive_rel,
            "sha256": digest,
            "media_type": kind,
            "mime_type": item["mime_type"],
            "file_size": item["file_size"],
            "source_relative_path": item["relative_path"],
        }

    linked: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for uid, refs in message_to_file_refs.items():
        seen: set[str] = set()
        for item in refs:
            meta = source_to_archive.get(item["relative_path"].casefold())
            if meta and meta["archive_path"] not in seen:
                linked[uid].append(meta)
                seen.add(meta["archive_path"])
    return manifest, linked, unresolved


def _load_csv_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    if not path.exists():
        return [], []
    with path.open("r", newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames:
            return [], []
        return list(reader.fieldnames), [dict(row) for row in reader]


def _confirm(prompt: str) -> bool:
    try:
        answer = input(prompt + " [y/N]: ").strip().casefold()
    except EOFError:
        return False
    return answer in {"y", "yes"}


def _append_audit(output: Path, rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    path = output / "audit_log.csv"
    exists = path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", newline="", encoding="utf-8-sig" if not exists else "utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=AUDIT_HEADERS, lineterminator="\n")
        if not exists or path.stat().st_size == 0:
            writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def _merge_media_manifest(output: Path, new_rows: list[dict[str, Any]]) -> tuple[int, int]:
    path = output / "media_manifest.csv"
    old_headers, old_rows = _load_csv_rows(path)
    key_field = "source_relative_path"
    existing_keys = {
        ((row.get(key_field) or "").casefold(), row.get("sha256") or "")
        for row in old_rows
    }
    appended = 0
    for row in new_rows:
        key = ((row.get(key_field) or "").casefold(), row.get("sha256") or "")
        if key not in existing_keys:
            old_rows.append({key_name: str(row.get(key_name, "")) for key_name in MEDIA_HEADERS})
            existing_keys.add(key)
            appended += 1
    headers = list(dict.fromkeys(old_headers + MEDIA_HEADERS))
    _write_dict_csv(path, headers, old_rows)
    return appended, len(old_rows)


def _merge_messages(
    output: Path, current_rows: list[dict[str, Any]], source_db_hash: str,
    *, update: bool, prune_missing: bool, confirm: Callable[[str], bool],
    skip_fields: set[str] | None = None, consider_missing: bool = True,
) -> dict[str, int]:
    path = output / "messages.csv"
    if path.exists() and not update:
        raise FileExistsError(
            f"Archive already contains messages.csv: {path}. Use --update to merge into it."
        )
    skip_fields = skip_fields or set()
    old_headers, old_rows_list = _load_csv_rows(path)
    old_headers_set = set(old_headers)
    headers = list(dict.fromkeys(old_headers + MESSAGE_HEADERS))
    old_by_uid: dict[str, dict[str, str]] = {}
    for row in old_rows_list:
        uid = row.get("message_uid", "")
        if not uid:
            # Migrate the earlier 0.2 exporter format without losing its row identity.
            uid = _message_identity(str(row.get("chat_id", "")), str(row.get("source_row_id", "")), row)
            row["message_uid"] = uid
        if uid not in old_by_uid:
            old_by_uid[uid] = row
        else:
            # Preserve duplicates from a malformed older archive using generated suffixes.
            suffix = 2
            candidate = f"{uid}-{suffix}"
            while candidate in old_by_uid:
                suffix += 1
                candidate = f"{uid}-{suffix}"
            row["message_uid"] = candidate
            old_by_uid[candidate] = row

    audit_rows: list[dict[str, Any]] = []
    added = changed = unchanged = 0
    current_uids: set[str] = set()
    for new_row in current_rows:
        uid = str(new_row["message_uid"])
        current_uids.add(uid)
        existing = old_by_uid.get(uid)
        if existing is None:
            added += 1
            new_row["archive_status"] = "present"
            old_by_uid[uid] = {key: str(new_row.get(key, "")) for key in headers}
            continue
        for field in headers:
            old_value = str(existing.get(field, ""))
            new_value = str(new_row.get(field, ""))
            if field in skip_fields:
                continue
            if field not in old_headers_set:
                # A field newly introduced by this exporter is a schema extension, not an overwrite.
                if new_value:
                    existing[field] = new_value
                continue
            if old_value == new_value or field == "message_uid":
                continue
            unchanged += 1
            if not update:
                continue
            prompt = (
                f"Message {uid[:12]} field '{field}' changed.\n"
                f"  archived: {old_value[:240]!r}\n"
                f"  current:  {new_value[:240]!r}\nOverwrite this field?"
            )
            if confirm(prompt):
                existing[field] = new_value
                changed += 1
                audit_rows.append({
                    "change_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "entity_type": "message",
                    "entity_id": uid,
                    "field_name": field,
                    "original_value_json": _json_dump(old_value),
                    "new_value_json": _json_dump(new_value),
                    "action": "overwrite_confirmed",
                    "source_database_sha256": source_db_hash,
                })

    missing = [uid for uid in old_by_uid if uid not in current_uids] if consider_missing else []
    pruned = 0
    if update and prune_missing:
        for uid in missing:
            existing = old_by_uid[uid]
            prompt = (
                f"Archived message {uid[:12]} is absent from the current database.\n"
                f"  archived text: {str(existing.get('text', ''))[:240]!r}\nDelete this archived row?"
            )
            if confirm(prompt):
                del old_by_uid[uid]
                pruned += 1
                audit_rows.append({
                    "change_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "entity_type": "message",
                    "entity_id": uid,
                    "field_name": "*",
                    "original_value_json": _json_dump(existing),
                    "new_value_json": "null",
                    "action": "delete_confirmed",
                    "source_database_sha256": source_db_hash,
                })

    ordered_rows = sorted(
        old_by_uid.values(),
        key=lambda row: (row.get("timestamp_utc", "") or "", row.get("source_row_id", "") or "", row.get("message_uid", "")),
    )
    _write_dict_csv(path, headers, ordered_rows)
    audit_count = _append_audit(output, audit_rows)
    return {
        "messages_added": added,
        "message_fields_overwritten": changed,
        "message_fields_different_but_not_overwritten": unchanged - changed,
        "messages_missing_from_current_source": len(missing),
        "messages_pruned_after_confirmation": pruned,
        "audit_entries_added": audit_count,
        "old_columns_migrated": len(old_headers_set),
    }


def _raw_snapshot(connection: sqlite3.Connection, output: Path, db_hash: str) -> dict[str, int]:
    snapshot_dir = output / "RawTables" / db_hash[:16]
    if snapshot_dir.exists():
        return {"snapshot_reused": 1}
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    for table in table_names(connection):
        cols = _columns(connection, table)
        safe_name = _safe_name(table)
        cursor = connection.execute(f"SELECT * FROM {quote_identifier(table)}")
        counts[table] = write_csv(snapshot_dir / f"{safe_name}.csv", cols, cursor)
    return counts


def _special_table_exports(
    connection: sqlite3.Connection,
    output: Path,
    tables: list[str],
    message_ids: dict[str, str],
    feature_snapshot_id: str,
    timezone_name: str,
    jids: dict[str, str],
    contacts: dict[str, str],
) -> dict[str, int]:
    """Export feature-table rows with common timestamp/author fields plus their full raw row."""
    features = {
        "group_events": ("group", "participant", "message_system", "subject"),
        "locations": ("location", "live_location"),
        "polls_and_votes": ("poll", "vote"),
        "events": ("event",),
        "call_related_tables": ("call_participant", "call_event", "call_leg"),
    }
    out: dict[str, int] = {}
    for output_name, tokens in features.items():
        selected = [table for table in tables if any(token in table.casefold() for token in tokens)]
        rows_out: list[dict[str, Any]] = []
        for table in selected:
            cols, rows = _table_rows(connection, table)
            message_fk = _column(cols, "message_row_id", "message_id", "parent_message_row_id")
            id_col = _column(cols, "_id", "id")
            timestamp_col = _column(
                cols, "timestamp", "created_timestamp", "updated_timestamp",
                "vote_timestamp", "location_timestamp", "event_timestamp", "time",
            )
            start_col = _column(cols, "start_timestamp", "started_timestamp", "sharing_start_timestamp")
            end_col = _column(cols, "end_timestamp", "ended_timestamp", "sharing_end_timestamp")
            author_col = _column(
                cols, "sender_jid_row_id", "author_jid_row_id", "creator_jid_row_id",
                "voter_jid_row_id", "participant_jid_row_id", "jid_row_id",
            )
            direct_author_col = _column(cols, "sender_jid", "author_jid", "creator_jid", "voter_jid", "participant_jid")
            duration_col = _column(cols, "duration_seconds", "duration", "sharing_duration")
            for row in rows:
                source_id = str(row.get(message_fk) or "") if message_fk else ""
                identity_jid = jids.get(str(row.get(author_col)), "") if author_col else ""
                if not identity_jid and direct_author_col:
                    identity_jid = str(row.get(direct_author_col) or "")
                identity_phone = _phone_from_jid(identity_jid)
                timestamp_value = row.get(timestamp_col) if timestamp_col else None
                timestamp_utc, timestamp_local = _timestamp_values(timestamp_value, timezone_name) if timestamp_col else ("", "")
                start_value = row.get(start_col) if start_col else timestamp_value
                end_value = row.get(end_col) if end_col else None
                start_utc, start_local = _timestamp_values(start_value, timezone_name) if start_value is not None else ("", "")
                end_utc, end_local = _timestamp_values(end_value, timezone_name) if end_value not in (None, "") else ("", "")
                duration_value = row.get(duration_col) if duration_col else ""
                if not end_utc and start_utc and duration_value not in (None, "") and duration_col == "duration_seconds":
                    try:
                        start_dt = datetime.fromisoformat(start_utc.replace("Z", "+00:00"))
                        end_utc, end_local = _timestamp_values(start_dt.timestamp() + float(duration_value), timezone_name)
                    except (TypeError, ValueError, OverflowError):
                        pass
                rows_out.append({
                    "source_table": table,
                    "source_row_id": str(row.get(id_col) or "") if id_col else "",
                    "message_uid": message_ids.get(source_id, ""),
                    "identity_jid": identity_jid,
                    "identity_phone": identity_phone,
                    "identity_custom_name": _custom_name(identity_phone, identity_jid, contacts),
                    "timestamp_source": str(timestamp_value) if timestamp_value is not None else "",
                    "timestamp_utc": timestamp_utc,
                    "timestamp_local": timestamp_local,
                    "start_timestamp_utc": start_utc,
                    "start_timestamp_local": start_local,
                    "end_timestamp_utc": end_utc,
                    "end_timestamp_local": end_local,
                    "duration_source": str(duration_value) if duration_value is not None else "",
                    "data_json": _json_dump({key: _json_value(value) for key, value in row.items()}),
                })
        if rows_out:
            headers = [
                "source_table", "source_row_id", "message_uid",
                "identity_jid", "identity_phone", "identity_custom_name",
                "timestamp_source", "timestamp_utc", "timestamp_local",
                "start_timestamp_utc", "start_timestamp_local",
                "end_timestamp_utc", "end_timestamp_local", "duration_source",
                "data_json",
            ]
            feature_dir = output / "FeatureTables" / feature_snapshot_id
            write_csv(feature_dir / f"{output_name}.csv", headers, ([row.get(h, "") for h in headers] for row in rows_out))
            out[output_name] = len(rows_out)
    return out


def _is_feature_table(table: str) -> bool:
    name = table.casefold()
    tokens = (
        "reaction", "message_add_on", "addon", "quoted", "reply",
        "group", "participant", "member", "message_system",
        "location", "poll", "vote", "event", "call", "receipt",
    )
    return any(token in name for token in tokens) and name not in {"message", "messages", "chat", "jid"}


def _merge_feature_state(
    connection: sqlite3.Connection,
    tables: list[str],
    output: Path,
    source_db_hash: str,
    *,
    update: bool,
    prune_missing: bool,
    confirm: Callable[[str], bool],
) -> dict[str, Any]:
    """Keep a field-level, append-first state for feature tables outside messages.csv."""
    state_dir = output / "FeatureState"
    state_dir.mkdir(parents=True, exist_ok=True)
    totals = {"feature_rows_added": 0, "feature_fields_overwritten": 0,
              "feature_fields_declined": 0, "feature_rows_missing": 0,
              "feature_rows_pruned_after_confirmation": 0,
              "feature_audit_entries_added": 0, "tables": {}}
    audit_rows: list[dict[str, Any]] = []

    for table in tables:
        if not _is_feature_table(table):
            continue
        columns = _columns(connection, table)
        table_info = connection.execute(f"PRAGMA table_info({quote_identifier(table)})").fetchall()
        primary_key = [row[1] for row in sorted(table_info, key=lambda row: row[5]) if row[5]]
        source_id_col = _column(columns, "_id", "id")
        if primary_key:
            identity_columns = primary_key
        elif source_id_col:
            distinct_count, non_null_count = connection.execute(
                f"SELECT COUNT(DISTINCT {quote_identifier(source_id_col)}), "
                f"COUNT({quote_identifier(source_id_col)}) FROM {quote_identifier(table)}"
            ).fetchone()
            identity_columns = [source_id_col] if distinct_count == non_null_count else []
        else:
            identity_columns = []
        target = state_dir / f"{_safe_name(table)}.csv"
        old_headers, old_rows = _load_csv_rows(target)
        if target.exists() and not update:
            raise FileExistsError(
                f"Feature-state file already exists: {target}. Use --update to merge into it."
            )
        headers = list(dict.fromkeys(old_headers + [
            "_wa_row_key", "_wa_source_table", "_wa_source_row_id", "_wa_first_source_database_sha256",
        ] + columns))
        old_by_key = {row.get("_wa_row_key", ""): row for row in old_rows if row.get("_wa_row_key")}
        seen_keys: set[str] = set()
        added = overwritten = declined = 0

        source_rows = connection.execute(f"SELECT * FROM {quote_identifier(table)}").fetchall()
        for ordinal, raw_row in enumerate(source_rows):
            record = dict(zip(columns, raw_row))
            if identity_columns:
                identity_value = [_json_value(record.get(column)) for column in identity_columns]
                identity_seed = _json_dump(identity_value)
            else:
                identity_seed = _json_dump({key: _json_value(value) for key, value in record.items()}) + f"#{ordinal}"
            row_key = hashlib.sha256(f"{table}\x1f{identity_seed}".encode("utf-8")).hexdigest()
            seen_keys.add(row_key)
            source_id = str(record.get(source_id_col) or "") if source_id_col else ""
            current = {
                "_wa_row_key": row_key,
                "_wa_source_table": table,
                "_wa_source_row_id": source_id,
                "_wa_first_source_database_sha256": source_db_hash,
            }
            for column, value in record.items():
                normalized = _csv_value(value)
                current[column] = "" if normalized is None else str(normalized)
            existing = old_by_key.get(row_key)
            if existing is None:
                added += 1
                old_by_key[row_key] = {key: str(current.get(key, "")) for key in headers}
                continue
            metadata_fields = {
                "_wa_row_key", "_wa_source_table", "_wa_source_row_id",
                "_wa_source_database_sha256",
            }
            for field in headers:
                # A column removed from a newer WhatsApp schema is not evidence
                # that its former value should be cleared. Preserve it as part
                # of the historical archive instead of prompting to erase it.
                if field not in columns and field not in metadata_fields:
                    continue
                new_value = str(current.get(field, ""))
                old_value = str(existing.get(field, ""))
                if old_value == new_value:
                    continue
                if field == "_wa_first_source_database_sha256":
                    # Immutable provenance: retain the first source hash for this row.
                    continue
                if field not in old_headers:
                    existing[field] = new_value
                    continue
                prompt = (
                    f"Feature row {table}:{source_id or row_key[:12]} field '{field}' changed.\n"
                    f"  archived: {old_value[:240]!r}\n"
                    f"  current:  {new_value[:240]!r}\nOverwrite this field?"
                )
                if confirm(prompt):
                    existing[field] = new_value
                    overwritten += 1
                    audit_rows.append({
                        "change_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                        "entity_type": "feature_row",
                        "entity_id": f"{table}:{row_key}",
                        "field_name": field,
                        "original_value_json": _json_dump(old_value),
                        "new_value_json": _json_dump(new_value),
                        "action": "overwrite_confirmed",
                        "source_database_sha256": source_db_hash,
                    })
                else:
                    declined += 1

        missing_keys = set(old_by_key) - seen_keys
        missing = len(missing_keys)
        pruned = 0
        if update and prune_missing:
            for missing_key in sorted(missing_keys):
                existing = old_by_key[missing_key]
                prompt = (
                    f"Feature row {table}:{existing.get('_wa_source_row_id') or missing_key[:12]} "
                    "is absent from the current database. Delete this archived row?"
                )
                if confirm(prompt):
                    del old_by_key[missing_key]
                    pruned += 1
                    audit_rows.append({
                        "change_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                        "entity_type": "feature_row",
                        "entity_id": f"{table}:{missing_key}",
                        "field_name": "*",
                        "original_value_json": _json_dump(existing),
                        "new_value_json": "null",
                        "action": "delete_confirmed",
                        "source_database_sha256": source_db_hash,
                    })
        totals["feature_rows_added"] += added
        totals["feature_fields_overwritten"] += overwritten
        totals["feature_fields_declined"] += declined
        totals["feature_rows_missing"] += missing
        totals["feature_rows_pruned_after_confirmation"] += pruned
        totals["tables"][table] = {
            "rows_in_current_source": len(source_rows),
            "rows_added": added,
            "fields_overwritten": overwritten,
            "fields_declined": declined,
            "rows_missing_from_current_source": missing,
            "rows_pruned_after_confirmation": pruned,
            "identity_columns": identity_columns,
            "identity_note": "primary key" if primary_key else "unique id column" if identity_columns else "row content plus row ordinal; changed rows may appear as additions if the table has no stable key",
        }
        ordered = sorted(
            old_by_key.values(),
            key=lambda row: (row.get("_wa_source_row_id", ""), row.get("_wa_row_key", "")),
        )
        _write_dict_csv(target, headers, ordered)

    totals["feature_audit_entries_added"] = _append_audit(output, audit_rows)
    return totals


def _export_calls_best_effort(
    connection: sqlite3.Connection,
    tables: list[str],
    output: Path,
    jids: dict[str, str],
    timezone_name: str,
    contacts: dict[str, str],
    feature_snapshot_id: str,
    own_phone: str,
) -> int:
    table = next((name for name in tables if name.casefold() in {"call_log", "call_history"}), None)
    if not table:
        return 0
    cols, rows = _table_rows(connection, table)
    jid_col = _column(cols, "jid_row_id", "peer_jid_row_id", "remote_jid_row_id")
    ts_col = _column(cols, "timestamp", "start_timestamp", "call_timestamp")
    end_col = _column(cols, "end_timestamp", "ended_timestamp", "call_end_timestamp")
    duration_col = _column(cols, "duration", "duration_seconds", "call_duration")
    video_col = _column(cols, "video_call", "is_video", "video")
    from_me_col = _column(cols, "from_me", "is_from_me", "initiated_by_me")
    result_col = _column(cols, "call_result", "result", "status")
    hangup_jid_col = _column(cols, "hangup_jid_row_id", "hung_up_by_jid_row_id", "ended_by_jid_row_id", "end_by_jid_row_id")
    hangup_direct_col = _column(cols, "hangup_jid", "hung_up_by_jid", "ended_by_jid")
    participants_col = _column(cols, "participants", "participant_list", "participants_json")
    output_rows = []
    for row in rows:
        jid = jids.get(str(row.get(jid_col)), "") if jid_col else ""
        peer_phone = _phone_from_jid(jid)
        peer_name = _custom_name(peer_phone, jid, contacts)
        from_me = _parse_bool(row.get(from_me_col)) if from_me_col else None
        direction = "outgoing" if from_me is True else "incoming" if from_me is False else ""
        if direction == "outgoing":
            author_phone = own_phone.strip()
            author_name = _custom_name(author_phone, author_phone, contacts)
        elif direction == "incoming":
            author_phone = peer_phone
            author_name = peer_name
        else:
            author_phone = author_name = ""
        started_utc, started_local = _timestamp_values(row.get(ts_col), timezone_name) if ts_col else ("", "")
        duration = row.get(duration_col) if duration_col else ""
        try:
            seconds = float(duration) if duration not in (None, "") else 0.0
        except (TypeError, ValueError):
            seconds = 0.0
        if end_col and row.get(end_col) not in (None, ""):
            ended_utc, ended_local = _timestamp_values(row.get(end_col), timezone_name)
        elif started_utc and duration not in (None, ""):
            start = datetime.fromisoformat(started_utc.replace("Z", "+00:00"))
            ended_utc, ended_local = _timestamp_values(start.timestamp() + seconds, timezone_name)
        else:
            ended_utc = ended_local = ""
        hangup_jid = jids.get(str(row.get(hangup_jid_col)), "") if hangup_jid_col else ""
        if not hangup_jid and hangup_direct_col:
            hangup_jid = str(row.get(hangup_direct_col) or "")
        hangup_phone = _phone_from_jid(hangup_jid)
        output_rows.append({
            "call_direction": direction,
            "call_author_phone": author_phone,
            "call_author_name": author_name,
            "peer_jid": jid,
            "peer_phone": peer_phone,
            "peer_custom_name": peer_name,
            "from_me": int(from_me) if from_me is not None else "",
            "call_started_utc": started_utc,
            "call_started_local": started_local,
            "duration_seconds": duration if duration is not None else "",
            "call_ended_utc": ended_utc,
            "call_ended_local": ended_local,
            "video_call": row.get(video_col) if video_col else "",
            "call_result": row.get(result_col) if result_col else "",
            "hangup_jid": hangup_jid,
            "hangup_phone": hangup_phone,
            "hangup_name": _custom_name(hangup_phone, hangup_jid, contacts),
            "participants_source": row.get(participants_col) if participants_col else "",
            "raw_row_json": _json_dump({key: _json_value(value) for key, value in row.items()}),
        })
    headers = [
        "call_direction", "call_author_phone", "call_author_name",
        "peer_jid", "peer_phone", "peer_custom_name", "from_me",
        "call_started_utc", "call_started_local", "duration_seconds",
        "call_ended_utc", "call_ended_local", "video_call", "call_result",
        "hangup_jid", "hangup_phone", "hangup_name", "participants_source", "raw_row_json",
    ]
    return write_csv(
        output / "FeatureTables" / feature_snapshot_id / "calls.csv",
        headers,
        ([row.get(h, "") for h in headers] for row in output_rows),
    )


def _export_reactions_best_effort(
    connection: sqlite3.Connection,
    tables: list[str],
    output: Path,
    feature_snapshot_id: str,
    message_ids: dict[str, str],
    jids: dict[str, str],
    timezone_name: str,
    contacts: dict[str, str],
) -> list[dict[str, Any]]:
    candidates = [
        table for table in tables
        if any(token in table.casefold() for token in ("reaction", "message_add_on", "addon"))
    ]
    exported: list[dict[str, Any]] = []
    for table in candidates:
        cols, rows = _table_rows(connection, table)
        target_col = _column(cols, "message_row_id", "message_id", "parent_message_row_id", "target_message_row_id")
        author_col = _column(cols, "sender_jid_row_id", "author_jid_row_id", "participant_jid_row_id", "jid_row_id")
        direct_author_col = _column(cols, "author_jid", "sender_jid", "participant_jid")
        emoji_col = _column(cols, "reaction", "emoji", "reaction_text", "text_data", "data", "value", "content")
        timestamp_col = _column(cols, "timestamp", "created_timestamp", "time", "message_timestamp")
        type_col = _column(cols, "type", "message_type", "addon_type", "subtype")
        for row in rows:
            raw_type = row.get(type_col) if type_col else None
            type_text = str(raw_type or "").casefold()
            table_implies_reaction = "reaction" in table.casefold()
            code_implies_reaction = raw_type == 56 or type_text in {"reaction", "message_reaction"}
            if not (table_implies_reaction or code_implies_reaction):
                continue
            source_id = str(row.get(target_col) or "") if target_col else ""
            author_jid = jids.get(str(row.get(author_col)), "") if author_col else ""
            if not author_jid and direct_author_col:
                author_jid = str(row.get(direct_author_col) or "")
            author_phone = _phone_from_jid(author_jid)
            emoji_value = row.get(emoji_col) if emoji_col else ""
            if isinstance(emoji_value, bytes):
                emoji_text = ""
            else:
                emoji_text = str(emoji_value or "")
            utc_text, local_text = _timestamp_values(row.get(timestamp_col), timezone_name) if timestamp_col else ("", "")
            exported.append({
                "message_uid": message_ids.get(source_id, ""),
                "reaction_emoji": emoji_text,
                "author_jid": author_jid,
                "author_phone": author_phone,
                "author_name": _custom_name(author_phone, author_jid, contacts),
                "timestamp_utc": utc_text,
                "timestamp_local": local_text,
                "source_table": table,
                "raw_row_json": _json_dump({key: _json_value(value) for key, value in row.items()}),
            })
    if not exported:
        return []
    headers = [
        "message_uid", "reaction_emoji", "author_jid", "author_phone", "author_name",
        "timestamp_utc", "timestamp_local", "source_table", "raw_row_json",
    ]
    write_csv(
        output / "FeatureTables" / feature_snapshot_id / "reactions.csv",
        headers,
        ([row.get(h, "") for h in headers] for row in exported),
    )
    return exported


def export_database(
    database: Path,
    output: Path,
    timezone_name: str = "Europe/Rome",
    *,
    media_dir: Path | None = None,
    update: bool = False,
    chat: str | None = None,
    own_phone: str = "",
    contacts_file: Path | None = None,
    prune_missing: bool = False,
    confirm: Callable[[str], bool] = _confirm,
) -> dict[str, Any]:
    database = database.resolve()
    output = output.resolve()
    if not database.is_file():
        raise FileNotFoundError(database)
    if media_dir is not None:
        media_dir = media_dir.resolve()
    elif update:
        # During update the Media folder can be omitted to update text only.
        media_dir = None
    output.mkdir(parents=True, exist_ok=True)
    db_hash = _database_sha256(database)
    contacts_path = contacts_file.resolve() if contacts_file else output / "contacts.csv"
    if (output / "messages.csv").exists() and not update:
        raise FileExistsError(
            f"Archive already contains messages.csv: {output / 'messages.csv'}. Use --update to merge into it."
        )
    contacts = _load_contacts(contacts_path)

    connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    connection.row_factory = None
    try:
        integrity = connection.execute("PRAGMA quick_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise RuntimeError(f"SQLite quick_check failed: {integrity!r}")
        tables = table_names(connection)
        jids = _jid_map(connection, tables)
        chats = _chat_map(connection, tables, jids)
        message_table, message_cols, mapping = _message_schema(connection, tables)
        if not message_table:
            raw_counts = _raw_snapshot(connection, output, db_hash)
            report = {
                "source_database": str(database), "source_database_sha256": db_hash,
                "sqlite_integrity": integrity[0], "timezone": timezone_name,
                "raw_tables": raw_counts,
                "warnings": ["No recognized message/messages table was found. Only raw tables were archived."],
            }
            report_path = output / "Reports" / f"report_{db_hash[:16]}.json"
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            return report

        feature_snapshot_id = f"{db_hash[:16]}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
        raw_messages = [dict(zip(message_cols, row)) for row in connection.execute(f"SELECT * FROM {quote_identifier(message_table)}")]
        current_rows: list[dict[str, Any]] = []
        message_ids: dict[str, str] = {}
        selected_message_uids: set[str] = set()
        chat_query = (chat or "").strip().casefold()
        for record in raw_messages:
            source_id = str(record.get(mapping["id"]) or "") if mapping["id"] else ""
            raw_chat_id = str(record.get(mapping["chat_id"]) or "") if mapping["chat_id"] else ""
            chat_jid = chats.get(raw_chat_id, {}).get("jid", "")
            chat_name = chats.get(raw_chat_id, {}).get("name", "")
            if not chat_jid and mapping["chat_jid"]:
                chat_jid = str(record.get(mapping["chat_jid"]) or "")
            if not chat_name:
                chat_name = chat_jid or raw_chat_id
            if chat_query and chat_query not in {raw_chat_id.casefold(), chat_jid.casefold(), chat_name.casefold()}:
                continue
            from_me_value = record.get(mapping["from_me"]) if mapping["from_me"] else ""
            parsed_from_me = _parse_bool(from_me_value)
            from_me = parsed_from_me is True
            raw_sender = record.get(mapping["sender_id"]) if mapping["sender_id"] else ""
            sender_jid = jids.get(str(raw_sender), "") if raw_sender not in (None, "") else ""
            if not sender_jid and raw_sender and isinstance(raw_sender, str):
                sender_jid = raw_sender
            if not sender_jid and not from_me and mapping["chat_jid"] and not chat_jid.endswith("@g.us"):
                sender_jid = str(record.get(mapping["chat_jid"]) or "")
            sender_phone = _phone_from_jid(sender_jid)
            if from_me:
                sender_phone = own_phone.strip()
                sender_jid = sender_phone
            timestamp_source = record.get(mapping["timestamp"]) if mapping["timestamp"] else ""
            timestamp_utc, timestamp_local = _timestamp_values(timestamp_source, timezone_name)
            text_value = record.get(mapping["text"]) if mapping["text"] else ""
            if isinstance(text_value, bytes):
                text_value = text_value.decode("utf-8", errors="replace")
            type_value = record.get(mapping["type"]) if mapping["type"] else ""
            status_value = record.get(mapping["status"]) if mapping["status"] else ""
            view_once_value = record.get(mapping["view_once"]) if mapping["view_once"] else ""
            is_view_once = _parse_bool(view_once_value) is True
            row_for_uid = {
                "key_id": record.get(mapping["key_id"]) if mapping["key_id"] else "",
                "timestamp_source": timestamp_source,
                "sender_phone": sender_phone,
                "text": text_value,
                "message_type": type_value,
            }
            uid = _message_identity(raw_chat_id or chat_jid, source_id, row_for_uid)
            message_ids[source_id] = uid
            selected_message_uids.add(uid)
            extra = {key: _json_value(value) for key, value in record.items() if key not in {
                mapping["id"], mapping["chat_id"], mapping["sender_id"], mapping["from_me"],
                mapping["timestamp"], mapping["text"], mapping["type"], mapping["status"], mapping["view_once"],
            }}
            current_rows.append({
                "message_uid": uid,
                "chat_id": raw_chat_id,
                "chat_jid": chat_jid,
                "chat_name": chat_name,
                "sender_jid": sender_jid,
                "sender_phone": sender_phone,
                "sender_name": _custom_name(sender_phone, sender_jid, contacts),
                "from_me": int(parsed_from_me) if parsed_from_me is not None else "",
                "timestamp_utc": timestamp_utc,
                "timestamp_local": timestamp_local,
                "timestamp_source": str(timestamp_source) if timestamp_source is not None else "",
                "message_type": type_value if type_value is not None else "",
                "text": text_value if text_value is not None else "",
                "status": status_value if status_value is not None else "",
                "is_view_once": int(is_view_once),
                "view_once_placeholder": "[View-once media]" if is_view_once else "",
                "reply_to_message_uid": "",
                "reply_to_text": "",
                "reactions_json": "[]",
                "media_paths": "[]",
                "media_metadata_json": "[]",
                "message_extras_json": _json_dump(extra),
                "source_table": message_table,
                "source_row_id": source_id,
                "archive_status": "present",
            })

        media_refs, detached_media_refs = _discover_media_references(
            connection, tables, message_table, message_ids
        )
        media_manifest_rows: list[dict[str, Any]] = []
        unresolved_media: list[dict[str, Any]] = []
        if media_dir is not None:
            media_files = _scan_media(media_dir)
            selected_uids = selected_message_uids if chat_query else None
            media_manifest_rows, linked_media, unresolved_media = _copy_media(
                media_files, output, media_refs, selected_uids
            )
            for row in current_rows:
                linked = linked_media.get(row["message_uid"], [])
                row["media_paths"] = _json_dump([item["archive_path"] for item in linked])
                row["media_metadata_json"] = _json_dump(linked)

        # Quoted-message/reply relationships are stored separately on some versions.
        replies_path = output / "FeatureTables" / feature_snapshot_id / "replies.csv"
        reply_rows: list[dict[str, Any]] = []
        reply_table = next((name for name in tables if "quoted" in name.casefold() or "reply" in name.casefold()), None)
        if reply_table:
            qcols, qrows = _table_rows(connection, reply_table)
            message_fk = _column(qcols, "message_row_id", "message_id", "parent_message_row_id")
            target_fk = _column(qcols, "quoted_message_row_id", "quoted_message_id", "reply_to_message_row_id", "target_message_row_id")
            quote_text_col = _column(qcols, "quoted_text", "text_data", "quoted_message_text", "text")
            uid_to_row = {row["message_uid"]: row for row in current_rows}
            for quote in qrows:
                source_id = str(quote.get(message_fk) or "") if message_fk else ""
                target_id = str(quote.get(target_fk) or "") if target_fk else ""
                source_uid = message_ids.get(source_id, "")
                target_uid = message_ids.get(target_id, "")
                quote_text = quote.get(quote_text_col) if quote_text_col else ""
                if source_uid and source_uid in uid_to_row:
                    uid_to_row[source_uid]["reply_to_message_uid"] = target_uid
                    uid_to_row[source_uid]["reply_to_text"] = quote_text or ""
                reply_rows.append({
                    "message_uid": source_uid,
                    "reply_to_message_uid": target_uid,
                    "reply_to_text": quote_text or "",
                    "source_row_json": _json_dump({key: _json_value(value) for key, value in quote.items()}),
                })
            if reply_rows:
                _write_dict_csv(replies_path, ["message_uid", "reply_to_message_uid", "reply_to_text", "source_row_json"], reply_rows)

        raw_counts = _raw_snapshot(connection, output, db_hash)
        special_counts = _special_table_exports(
            connection, output, tables, message_ids, feature_snapshot_id,
            timezone_name, jids, contacts,
        )
        reaction_rows = _export_reactions_best_effort(
            connection, tables, output, feature_snapshot_id, message_ids, jids, timezone_name, contacts
        )
        reactions_by_message: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for reaction in reaction_rows:
            if reaction.get("message_uid"):
                reactions_by_message[str(reaction["message_uid"])].append({
                    "emoji": reaction.get("reaction_emoji", ""),
                    "author_phone": reaction.get("author_phone", ""),
                    "author_name": reaction.get("author_name", ""),
                    "timestamp_utc": reaction.get("timestamp_utc", ""),
                    "timestamp_local": reaction.get("timestamp_local", ""),
                })
        for row in current_rows:
            row["reactions_json"] = _json_dump(reactions_by_message.get(row["message_uid"], []))
        call_count = _export_calls_best_effort(connection, tables, output, jids, timezone_name, contacts, feature_snapshot_id, own_phone)

        merge_result = _merge_messages(
            output, current_rows, db_hash, update=update,
            prune_missing=prune_missing, confirm=confirm,
            skip_fields=(set() if media_dir is not None else {"media_paths", "media_metadata_json"})
            | (set() if any("reaction" in table.casefold() or "message_add_on" in table.casefold() or "addon" in table.casefold() for table in tables) else {"reactions_json"}),
            consider_missing=not bool(chat_query),
        )
        feature_state = _merge_feature_state(
            connection, tables, output, db_hash, update=update,
            prune_missing=prune_missing, confirm=confirm,
        )
        media_added, media_manifest_count = _merge_media_manifest(output, media_manifest_rows) if media_dir is not None else (0, 0)

        if unresolved_media:
            unresolved_path = output / "unresolved_media_refs.csv"
            unresolved_headers = ["message_uid", "source_table", "source_row_id", "reference", "media_name", "mime_type", "file_size", "media_hash_source"]
            unresolved_path = output / "FeatureTables" / feature_snapshot_id / "unresolved_media_refs.csv"
            _write_dict_csv(unresolved_path, unresolved_headers, unresolved_media)

        report = {
            "source_database": str(database),
            "source_database_sha256": db_hash,
            "feature_tables_snapshot": feature_snapshot_id,
            "sqlite_integrity": integrity[0],
            "timezone": timezone_name,
            "message_table": message_table,
            "chat_filter": chat or "all chats",
            "chat_filter_scope": (
                "messages.csv and linked media only; raw-table snapshots and generic feature exports may contain rows from other chats"
                if chat_query else "all chats"
            ),
            "messages_in_current_source_for_filter": len(current_rows),
            "message_merge": merge_result,
            "feature_state_merge": feature_state,
            "media_source_directory": str(media_dir) if media_dir else None,
            "update_mode": bool(update),
            "media_files_indexed_this_run": len(media_manifest_rows),
            "media_manifest_rows_added": media_added,
            "media_manifest_total_rows": media_manifest_count,
            "media_references_unresolved": len(unresolved_media),
            "database_media_references_without_message_link": len(detached_media_refs),
            "special_table_csv_rows": special_counts,
            "reactions_best_effort_rows": len(reaction_rows),
            "calls_best_effort_rows": call_count,
            "raw_table_snapshot": raw_counts,
            "contacts_file": str(contacts_path),
            "limitations": [
                "Media files are copied byte-for-byte, indexed by SHA-256, and stored once per identical content; message links are best-effort based on database file_path/media_name references.",
                "Contact names are custom labels read only from contacts.csv; names stored by WhatsApp are not used as your custom labels.",
                "sender_phone for messages sent by the device owner is blank unless --own-phone is supplied.",
                "LID/group identifiers are not guessed to be phone numbers; a separate LID-to-phone source is needed for those mappings.",
                "Replies and call fields are mapped only where recognizable columns exist. Reaction, group-event, poll, event and live-location tables are preserved in raw snapshots and convenience CSVs; their semantics still require schema-specific validation against this database version.",
                "Rows absent from a later source are retained unless --prune-missing is used and deletion is confirmed individually.",
                "No existing media file is overwritten: content-addressed filenames preserve prior versions.",
            ],
        }
        report_path = output / "Reports" / f"report_{db_hash[:16]}.json"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        if report_path.exists():
            report_path = output / "Reports" / f"report_{db_hash[:16]}_rerun_{datetime.now().strftime('%Y%m%d%H%M%S')}.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        report["report_file"] = str(report_path)
        return report
    finally:
        connection.close()
