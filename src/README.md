# WA Archiver 0.2.0 — decrypt and export milestone

This release replaces the earlier rooted acquisition assumption with a local,
non-root backup workflow. It provides:

1. A safe wrapper around the established `wa-crypt-tools` `wadecrypt` utility.
2. SQLite integrity validation after decryption.
3. A read-only SQLite exporter that exports **every source table** to separate
   UTF-8 CSV files under `Exports/RawTables/`.
4. A best-effort `messages.csv` mapping for recognizable `message` / `messages`
   tables.
5. A schema inspection command.

## Important scope statement

This is a working decryption + loss-preserving raw-table export milestone,
not yet the final schema-certified semantic exporter requested for every
WhatsApp feature. WhatsApp's schema changes, and the actual decrypted database
must be inspected before assigning meaning to columns for reactions, calls,
polls, events, group changes and live-location updates.

The raw table CSVs preserve every database column and row (binary values are
JSON/base64-like byte representations? No: Python JSON's bytes encoding is
not defined, so the exporter writes byte values as JSON arrays of integers).
They are the fallback against data loss while the schema-specific adapters are
developed. Do not treat `messages.csv` as a complete semantic archive yet.

## Requirements

- Python 3.10+
- `wa-crypt-tools` for `.crypt15` decryption
- A local copy of `Databases/` and `Media/` (already acquired by the user)

Install in PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[decrypt,test]"
```

`wa-crypt-tools` is GPL-3.0 and is installed as a separate dependency; this
project does not copy its implementation. It documents the `wadecrypt
[keyfile] [encrypted] [decrypted]` interface and supports `.crypt12`,
`.crypt14`, `.crypt15`.

## Decrypt your current backup

Prefer a key file stored outside the source backup folder and protected by
Windows account permissions. Do not put the key in PowerShell command history.

```powershell
wa-archiver decrypt `
  "D:\WhatsAppSource\Databases\msgstore.db.crypt15" `
  --key-file "D:\Private\WhatsApp\encrypted_backup.key" `
  --out "D:\WhatsAppWork\decrypted\msgstore.db"
```

Alternatively, enter the key interactively without echoing it:

```powershell
wa-archiver decrypt `
  "D:\WhatsAppSource\Databases\msgstore.db.crypt15" `
  --key-stdin `
  --out "D:\WhatsAppWork\decrypted\msgstore.db"
```

The command refuses to overwrite an existing output. It does not enable
`wadecrypt`'s force/overwrite option. It validates the SQLite header and
`PRAGMA quick_check`; ZIP multi-file payloads are identified but not extracted.

## Inspect the decrypted database

```powershell
wa-archiver inspect "D:\WhatsAppWork\decrypted\msgstore.db" `
  > "D:\WhatsAppWork\schema-inventory.json"
```

The output contains table and column names and CREATE TABLE SQL, but no row
contents. Review it for private schema details before sharing.

## Export all tables

```powershell
wa-archiver export "D:\WhatsAppWork\decrypted\msgstore.db" `
  --out "D:\WhatsAppWork\Exports" `
  --timezone Europe/Rome
```

Outputs:

```text
Exports/
├── messages.csv                 # best-effort common-column mapping
├── export_report.json
└── RawTables/
    ├── chat.csv
    ├── jid.csv
    ├── message.csv
    ├── message_add_on.csv
    ├── message_media.csv
    └── ... one CSV per source table
```

Every table is exported in full. CSV files are UTF-8 with BOM for Excel
compatibility. Text, emojis and Unicode are preserved. BLOB values are
serialized as JSON arrays of byte values.

## Incremental backup warning

WhatsApp `msgstore-increment-*.db.crypt15` files are delta snapshots, not
independent full SQLite databases. Do **not** decrypt each one and treat it as
a complete message history. Replay them in the correct order using a tool
that explicitly supports WhatsApp's incremental backup format, such as
WhatsApp Backup Tools (`wab-archiver`). This release does not implement delta
replay itself. Preserve all increments unchanged.

Official project documentation:
- https://github.com/auanasgheps/whatsapp-backup-tools
- https://github.com/ElDavoo/wa-crypt-tools

## Tests

```powershell
python -m pytest
```

## Security

- Never upload the 64-digit key or decrypted database.
- Keep source encrypted backups immutable.
- Decrypted databases contain private messages and potentially cryptographic
  material; store them on encrypted local storage.
- The exporter opens the source SQLite database read-only.
- No network access or telemetry is used by this package.
