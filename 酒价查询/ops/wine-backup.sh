#!/usr/bin/env bash
set -euo pipefail
umask 077

backup_dir="${BACKUP_DIR:-/home/ubuntu/wine_backups/daily}"
stamp="${BACKUP_STAMP:-$(date +%Y%m%d-%H%M%S-%N)}"

install -d -m 700 -o ubuntu -g ubuntu "$backup_dir"
exec 9>"$backup_dir/.backup.lock"
flock -n 9 || { echo 'Another backup is running' >&2; exit 1; }

BACKUP_DIR="$backup_dir" STAMP="$stamp" /home/ubuntu/wine/venv/bin/python - <<'PY'
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile

registry = os.environ.get("OWNER_DATABASE", "/home/ubuntu/wine/owners.db")
if not os.path.isfile(registry):
    raise RuntimeError("Owner registry missing; backup aborted")
from pathlib import Path
manifest_path = os.path.join(os.environ["BACKUP_DIR"],
                             "manifest-%s.json" % os.environ["STAMP"])
if os.path.exists(manifest_path):
    raise RuntimeError("Backup set already exists; refusing overwrite")
# Enumerate stores from the registry SNAPSHOT, so every restored owner points
# to a store included in this set even if a new owner registers during backup.
registry_snapshot = sqlite3.connect(":memory:")
with sqlite3.connect(Path(registry).resolve().as_uri() + "?mode=ro", uri=True) as conn:
    conn.backup(registry_snapshot)
paths = [registry] + [row[0] for row in registry_snapshot.execute("SELECT db_path FROM owners")]
default_database = os.environ.get("DEFAULT_STORE_DATABASE")
if default_database:
    paths.append(default_database)
paths = list(dict.fromkeys(str(Path(path).resolve()) for path in paths))
for path in paths:
    if not os.path.isfile(path):
        raise RuntimeError("Registered database missing; backup aborted")
manifest = []
for index, path in enumerate(paths):
    if not os.path.isfile(path):
        raise RuntimeError("Registered database missing; backup aborted")
    label = "%03d-%s" % (index, os.path.splitext(os.path.basename(path))[0])
    raw = os.path.join(os.environ["BACKUP_DIR"], "%s-%s.sqlite.tmp" % (label, os.environ["STAMP"]))
    final = raw[:-4] + ".gz"
    partial = final + ".partial"
    source = registry_snapshot if index == 0 else sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    target = sqlite3.connect(raw)
    with target:
        source.backup(target)
    if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise RuntimeError("Backup integrity check failed: " + label)
    target.close()
    source.close()
    with open(raw, "rb") as src, gzip.open(partial, "wb") as dst:
        shutil.copyfileobj(src, dst)
    # Exercise decompression and opening a restored copy before accepting it.
    with tempfile.TemporaryDirectory(prefix="wine-restore-check-") as temp:
        restored_path = os.path.join(temp, "restored.db")
        with gzip.open(partial, "rb") as src, open(restored_path, "wb") as dst:
            shutil.copyfileobj(src, dst)
        restored = sqlite3.connect(restored_path)
        try:
            if restored.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Restore check failed: " + label)
        finally:
            restored.close()
    print("RESTORE_VERIFIED", label)
    os.remove(raw)
    os.replace(partial, final)
    os.chmod(final, 0o600)
    digest = hashlib.sha256()
    with open(final, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    manifest.append({"source": str(Path(path).resolve()),
                     "backup": os.path.basename(final),
                     "sha256": digest.hexdigest()})
with open(manifest_path + ".partial", "w", encoding="utf-8") as stream:
    json.dump(manifest, stream, ensure_ascii=False, indent=2)
os.replace(manifest_path + ".partial", manifest_path)
os.chmod(manifest_path, 0o600)
print("MANIFEST", manifest_path)
PY
if [[ "$backup_dir" == "/home/ubuntu/wine_backups/daily" ]]; then
  find "$backup_dir" -maxdepth 1 -type f \( -name '*.sqlite.gz' -o -name 'manifest-*.json' \) -mtime +14 -delete
fi
