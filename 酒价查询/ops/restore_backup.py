"""Verify a complete backup and restore a standalone clone, never live paths.

Usage: python restore_backup.py MANIFEST --restore-dir NEW_EMPTY_DIRECTORY
The cloned registry is rewritten to point at cloned shop databases.
"""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
from contextlib import closing


def restore(manifest, destination):
    manifest = Path(manifest).resolve()
    destination = Path(destination).resolve()
    entries = json.loads(manifest.read_text(encoding='utf-8'))
    if not entries or len({e['source'] for e in entries}) != len(entries):
        raise ValueError('Empty or duplicate backup sources')
    if len({e['backup'] for e in entries}) != len(entries):
        raise ValueError('Duplicate backup names')
    # Check all compressed files before creating any restore output.
    for entry in entries:
        name = entry['backup']
        if Path(name).name != name or '/' in name or '\\' in name:
            raise ValueError('Unsafe backup filename')
        compressed = manifest.parent / name
        if hashlib.sha256(compressed.read_bytes()).hexdigest() != entry['sha256']:
            raise ValueError('Backup checksum mismatch: ' + name)
    if destination.exists() and any(destination.iterdir()):
        raise ValueError('Restore destination must be empty')
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    mapping = {}
    for index, entry in enumerate(entries):
        target = destination / ('%03d-%s' % (index, Path(entry['source']).name))
        with gzip.open(manifest.parent / entry['backup'], 'rb') as source:
            with target.open('xb') as output:
                import shutil
                shutil.copyfileobj(source, output)
        target.chmod(0o600)
        connection = sqlite3.connect(target)
        try:
            if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('Restored database integrity failed')
        finally:
            connection.close()
        mapping[entry['source']] = str(target)
    registry = mapping[entries[0]['source']]
    with closing(sqlite3.connect(registry)) as connection, connection:
        rows = connection.execute('SELECT db_path FROM owners').fetchall()
        for (original,) in rows:
            # Backups normalize source paths; registry paths are normally absolute.
            clone = mapping.get(str(Path(original).resolve()))
            if clone is None:
                raise ValueError('Registered store missing from backup set')
            connection.execute('UPDATE owners SET db_path=? WHERE db_path=?', (clone, original))
    print(json.dumps({'result': 'RESTORE_OK', 'databases': len(entries),
        'registered_stores': len(rows), 'clone_registry': registry,
        'destination': str(destination)}, ensure_ascii=False))
    return mapping


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest')
    parser.add_argument('--restore-dir', required=True)
    arguments = parser.parse_args()
    restore(arguments.manifest, arguments.restore_dir)
