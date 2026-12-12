from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import zipfile
from pathlib import Path


class DecryptionError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_sqlite(path: Path) -> None:
    with path.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\x00":
            raise DecryptionError(
                f"Decrypted output is not a SQLite database: {path.name}"
            )
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        result = connection.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise DecryptionError(f"SQLite quick_check failed: {result!r}")
    finally:
        connection.close()


def decrypt_backup(
    encrypted: Path,
    key: str | Path,
    output: Path,
    *,
    wadecrypt: str = "wadecrypt",
) -> dict[str, object]:
    encrypted = encrypted.resolve()
    output = output.resolve()
    if not encrypted.is_file():
        raise FileNotFoundError(encrypted)
    if output.exists():
        raise FileExistsError(
            f"Refusing to overwrite existing output: {output}"
        )
    output.parent.mkdir(parents=True, exist_ok=True)

    key_arg = str(key)
    key_path = Path(key_arg).resolve()

    if key_path.exists():
        key_arg = key_path.read_text()
    else:
        # The key is passed as a process argument only when it is a 64-hex key.
        # Prefer a protected key file to avoid command-line/process-list exposure.
        compact = key_arg.replace(" ", "").replace("-", "").replace("\n", "")
        if len(compact) != 64 or any(c not in "0123456789abcdefABCDEF" for c in compact):
            raise ValueError("Key must be a key-file path or a 64-character hexadecimal key.")
        key_arg = compact

    command = [wadecrypt, key_arg, str(encrypted), str(output)]
    try:
        completed = subprocess.run(
            command, check=False, capture_output=True, text=True, encoding="utf-8",
            errors="replace"
        )
    except FileNotFoundError as exc:
        raise DecryptionError(
            "wadecrypt was not found. Install the optional dependency with "
            "`python -m pip install -e \".[decrypt]\"`."
        ) from exc

    if completed.returncode != 0:
        output.unlink(missing_ok=True)
        detail = (completed.stderr or completed.stdout).strip()
        raise DecryptionError(
            f"wadecrypt failed with exit code {completed.returncode}: {detail}"
        )
    if not output.is_file():
        raise DecryptionError("wadecrypt reported success but produced no output.")

    # Some crypt15 files are multi-file ZIP payloads (for example auxiliary backups).
    if zipfile.is_zipfile(output):
        return {
            "encrypted_file": str(encrypted),
            "encrypted_sha256": sha256_file(encrypted),
            "decrypted_file": str(output),
            "decrypted_sha256": sha256_file(output),
            "payload_type": "zip",
            "note": "Multi-file payload; extract into a new empty directory for inspection.",
            "stdout": completed.stdout.strip(),
        }

    try:
        validate_sqlite(output)
    except Exception:
        output.unlink(missing_ok=True)
        raise

    return {
        "encrypted_file": str(encrypted),
        "encrypted_sha256": sha256_file(encrypted),
        "decrypted_file": str(output),
        "decrypted_sha256": sha256_file(output),
        "payload_type": "sqlite",
        "stdout": completed.stdout.strip(),
    }
