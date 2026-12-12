# WA Archiver 0.0.2

Local-first WhatsApp Android backup decryptor, SQLite exporter and media archiver.
The original decryptor is retained; this release substantially expands the export
and archive-update path.

## What 0.0.2 adds

- Copies files from the local WhatsApp `Media/` directory byte-for-byte, without
  recompression or resizing, and verifies each copied file with SHA-256.
- Connects modern `message_media.message_row_id` records to messages, using
  `file_path` / `media_name` to resolve files. It also checks recognizable
  attachment tables in other schemas.
- Writes attachment paths and metadata into `messages.csv` and creates
  `media_manifest.csv` so every copied file can be traced to its original
  relative path.
- Deduplicates identical media by SHA-256, including files already present in an
  existing archive. A repeated sticker is stored once even when WhatsApp gives it
  a different source filename on a later update. The same rule is used for other media.
- Uses content-addressed filenames in `Media/<type>/`, so a changed source file
  creates a new archived file instead of overwriting an earlier one.
- Reads user-defined contact labels from `contacts.csv`; WhatsApp's own contact
  display names are not substituted for the user's labels.
- Merges an updated database into an existing `messages.csv`. New message rows
  are added automatically. Each changed field of an existing message prompts
  separately before being overwritten. Confirmed changes are written to
  `audit_log.csv` with the original and new values.
- Does not automatically delete rows absent from a later backup. Use
  `--prune-missing` to request individual deletion confirmations; confirmed
  deletions are also audited.
- Preserves complete source-table snapshots under a database-hash-specific
  directory, so later exports do not replace earlier raw snapshots.
- Adds best-effort convenience CSVs for reactions, replies, calls, group
  metadata/system rows, locations, polls/votes and events where those tables
  exist. The raw per-table snapshots remain the authoritative fallback.

## Requirements

- Python 3.10 or later.
- `wa-crypt-tools` for backup decryption.
- A decrypted `msgstore.db` and a local copy of the WhatsApp `Media/` directory.

Install from this source directory in PowerShell:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[decrypt,test]"
```

The decrypt command is the existing working path from the previous release. For
example:

```powershell
wa-archiver decrypt `
  "D:\WhatsAppSource\Databases\msgstore.db.crypt15" `
  --key-file "D:\Private\WhatsApp\encrypted_backup.key" `
  --out "D:\WhatsAppWork\decrypted\msgstore.db"
```

Do not put the 64-character backup key directly in a shell command or share it.
Security note: the preserved decryptor invokes `wadecrypt` as a child process and
passes the key to it as a process argument. `--key-file` keeps the key out of your
PowerShell command history, but the key may still be visible to local process
inspection tools while decryption is running. Run it only on a trusted local
machine. The CSV exporter itself does not need the key.

## First export

Pass the path to the *Media* directory itself, not its parent `WhatsApp/` folder:

```powershell
wa-archiver export `
  "D:\WhatsAppWork\decrypted\msgstore.db" `
  --media-dir "D:\WhatsAppSource\Media" `
  --out "D:\WhatsAppArchives\FullBackup" `
  --timezone "Europe/Rome" `
  --own-phone "+39XXXXXXXXXX"
```

`--own-phone` is optional, but it is needed to fill `sender_phone` on messages
sent by the phone owner. Incoming sender numbers are resolved from the database's
JID records when they are available.

To export only a particular conversation, add `--chat`. It accepts the exact
chat row ID, JID, or chat subject/name shown in the database:

```powershell
wa-archiver export `
  "D:\WhatsAppWork\decrypted\msgstore.db" `
  --media-dir "D:\WhatsAppSource\Media" `
  --out "D:\WhatsAppArchives\FamilyChat" `
  --chat "123456789-123456@g.us" `
  --timezone "Europe/Rome"
```

Without `--chat`, all messages and all files under `Media/` are included. With
`--chat`, `messages.csv` and linked media are filtered to that chat. **Important:**
this is not yet a privacy-isolated single-chat export: `RawTables/` is a snapshot
of the entire source database, and some generic `FeatureTables/` exports may also
contain rows from other chats. Do not share a `--chat` archive as though it only
contains that conversation. The run report records this scope limitation. Any
unresolved media references are listed separately in the versioned
`FeatureTables/` directory.

## Custom sender names

The first run creates an empty `contacts.csv` in the archive directory:

```csv
phone_or_jid,custom_name
```

Fill it with your own labels, for example:

```csv
phone_or_jid,custom_name
+391234567890,Alice
+399876543210,Bob
```

You may use a complete JID instead of a phone number for an account whose
phone number is not present in the database. The tool does not guess a phone
number from `@lid` identifiers. The custom labels are used for message senders,
reaction authors and call peers where those identities can be resolved.

To apply changed labels to an existing archive, run the update command below.
Each changed `sender_name` value will prompt for confirmation.

## Update an existing archive

Use the same archive directory on every update. Include `--media-dir` whenever
you want the media index and message-to-media links refreshed:

```powershell
wa-archiver export `
  "D:\WhatsAppWork\decrypted\msgstore.db" `
  --media-dir "D:\WhatsAppSource\Media" `
  --out "D:\WhatsAppArchives\FullBackup" `
  --timezone "Europe/Rome" `
  --own-phone "+39XXXXXXXXXX" `
  --update
```

Update rules:

1. New message identities are appended automatically.
2. Existing message fields are compared one by one. Each changed field shows the
   old and new value and requires an explicit `y` before it is replaced. The
   default is **no**.
3. Each confirmed overwrite is appended to `audit_log.csv`, including the
   message identity, field, original value, new value, UTC change time and
   source database hash.
4. Feature tables (reactions/add-ons, replies, group/member records, locations,
   polls/votes, events, calls and receipts) are also merged into `FeatureState/`.
   Each row is matched by its primary key or ID; changed fields prompt
   individually, and new rows are added automatically. Tables without a stable
   row key use a content-and-order identity, so a changed row may be appended
   instead of treated as an overwrite.
5. If `--media-dir` is omitted during an update, existing `media_paths` and
   `media_metadata_json` fields are left alone. This makes a text-only update
   possible without accidentally clearing previous attachment links. Feature-table
   columns that disappear from a newer schema are retained rather than treated as
   empty values to overwrite.
6. Previously archived message and feature rows missing from the new database
   are retained by default. To ask about deleting them individually, add
   `--prune-missing`. Each confirmed deletion is separately recorded in
   `audit_log.csv`. This option cannot be combined with `--chat`.
7. Existing media files are never replaced. A file with changed contents is
   stored as a new content-addressed file; a changed message attachment link is
   subject to the normal per-field confirmation.

A single run against the same source database and same archive should not create
new message rows. Re-exporting the same database without `--update` is refused
when `messages.csv` already exists.

## Archive layout

```text
Archive/
├── messages.csv
├── contacts.csv
├── media_manifest.csv
├── audit_log.csv                 # appears after first confirmed change
├── Media/
│   ├── images/
│   ├── videos/
│   ├── stickers/
│   ├── audio/
│   ├── documents/
│   └── other/
├── RawTables/
│   └── <database-sha256-prefix>/  # one CSV per source SQLite table
├── FeatureTables/
│   └── <run-id>/                  # best-effort normalized CSV snapshots; never replaced
├── FeatureState/
│   └── <table>.csv                # field-by-field merged state for special tables
└── Reports/
    └── report_<database-sha256-prefix>.json
```

`messages.csv` includes one row per message and fields for sender JID, phone and
custom name, UTC and local timestamps, text, message type, replies, reactions,
view-once flag/placeholder, media paths and source identifiers. Multi-valued
fields (reactions, media paths, media metadata and extra message columns) are
JSON strings inside the CSV cells.

`media_manifest.csv` maps each original relative media path to the archived path,
media category, MIME type, file size, SHA-256 and linked message IDs. If two
source files have identical contents, they point to the same archived file.

`RawTables/` is deliberately retained. It is the loss-preserving record of the
schema actually present in your decrypted database. Each snapshot directory is
keyed by the source database's SHA-256; a later database creates a new directory
instead of replacing the previous snapshot. `FeatureState/` is the current
field-level merged view of the feature tables: changed values require confirmation,
new rows are appended automatically, and rows missing from later backups are kept
unless individually pruned with `--prune-missing`. `FeatureTables/` contains
versioned convenience exports from each run, so older interpretations are retained.

## Current limitations — important

WhatsApp changes its Android schema. This release has a generic adapter for the
modern `message` / `chat` / `jid` / `message_media` layout and common legacy
message-table aliases, but it has not been calibrated against your particular
`msgstore.db` because that database was not included with the source tree.

Consequently:

- Media copying, content hashing, message-to-media linking, message/feature-state
  updates, per-field confirmations and auditing are implemented and covered by
  synthetic tests. Real-database path matching still needs to be checked against
  your own schema inventory and the contents of your `Media/` folder.
- Reactions are normalized when recognizable reaction/add-on columns are
  present. Reply links and basic call timing are normalized where recognizable
  columns exist.
- Group metadata changes, group membership history, poll options/votes,
  events, and live-location sessions/updates are exported in their own
  convenience CSVs where identifiable, and are always retained in the raw
  per-table snapshots. Their detailed semantics (for example, mapping every
  participant and every update event) are not yet certified for your exact
  WhatsApp version.
- The current `calls.csv` contains the fields exposed by a recognizable
  `call_log` table, including inferred call direction/author, duration and
  audio/video flag when present. Duration is treated as seconds unless your
  source schema indicates otherwise. The exporter cannot invent participant
  answers or the identity of the person who hung up
  when the source schema does not record those details.
- A blank sender phone can mean the source stores an LID or does not contain a
  resolvable phone number. The tool intentionally does not guess.
- View-once placeholders are emitted only when the database explicitly exposes
  a recognizable view-once flag. If the backup omits that flag or the media
  object entirely, this exporter cannot reliably infer that an absent file was
  view-once content.
- This project exports the backup contents; it does not fetch newly downloaded
  media from WhatsApp servers or bypass WhatsApp's retention rules.

A decrypted database and its `Media/` tree are private data. Keep them on
encrypted local storage. Do not send the 64-digit key, decrypted database or
media folder to anyone. The exporter itself does not use a network connection.

## Tests

```powershell
python -m pytest
```

The synthetic tests cover modern normalized tables, Unicode text, custom names,
media copying and linking, SHA-256 deduplication behavior, replies, reactions,
calls, automatic additions, declined overwrites, confirmed overwrites and the
audit file. A successful synthetic test run does not replace validation against
your WhatsApp database version.
