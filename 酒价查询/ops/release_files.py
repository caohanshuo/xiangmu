"""Checksum managed source files and safely apply/undo a source-only release."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil


def entries(root, manifest=None):
    root = Path(root).resolve()
    rows = json.loads(Path(manifest or root / 'release-manifest.json').read_text())
    for name in rows:
        p = PurePosixPath(name)
        allowed = (len(p.parts) == 1 and name in (
            'app.py', 'config.py', 'db.py', 'models.py', 'tenants.py', 'requirements.txt',
            'start.sh', 'migrate_to_db.py', 'migrate_add_inventory.py')) or (
            len(p.parts) > 1 and p.parts[0] in ('templates', 'static', 'store', 'ops', 'tests'))
        if not allowed or p.is_absolute() or '..' in p.parts:
            raise ValueError('Forbidden release path: ' + name)
        target = root / name
        if target.resolve() != target or target.is_symlink():
            raise ValueError('Symlink release path: ' + name)
    return rows


def verify(root, manifest=None):
    root = Path(root).resolve()
    rows = entries(root, manifest)
    for name, expected in rows.items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
            raise ValueError('Release checksum mismatch: ' + name)
    return rows


def replace(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = (target.stat().st_mode & 0o777) if target.exists() else (0o755 if target.suffix == '.sh' else 0o644)
    temporary = target.with_name(target.name + '.release-tmp')
    shutil.copy2(source, temporary)
    temporary.chmod(mode)
    os.replace(temporary, target)


def apply(source, target, backup):
    source, target, backup = map(lambda p: Path(p).resolve(), (source, target, backup))
    rows = verify(source)
    entries(target, source / 'release-manifest.json')
    backup.mkdir(parents=True, exist_ok=True)
    state_file = backup / 'code-state.json'
    if state_file.exists():
        raise ValueError('Rollback snapshot already exists')
    state = {}
    for name in rows:
        destination = target / name
        state[name] = destination.exists()
        if destination.exists():
            saved = backup / 'code' / name
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(destination, saved)
    state_file.write_text(json.dumps(state, indent=2))
    for name in rows:
        replace(source / name, target / name)
    verify(target, source / 'release-manifest.json')


def rollback(target, backup):
    target, backup = map(lambda p: Path(p).resolve(), (target, backup))
    state = json.loads((backup / 'code-state.json').read_text())
    entries(target, backup / 'code-state.json')
    for name, existed in state.items():
        destination = target / name
        if existed:
            replace(backup / 'code' / name, destination)
        elif destination.exists():
            destination.unlink()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='operation', required=True)
    check = sub.add_parser('verify')
    check.add_argument('root'); check.add_argument('--manifest')
    put = sub.add_parser('apply')
    put.add_argument('source'); put.add_argument('target'); put.add_argument('backup')
    undo = sub.add_parser('rollback')
    undo.add_argument('target'); undo.add_argument('backup')
    args = parser.parse_args()
    if args.operation == 'verify':
        print('HASHES_OK', len(verify(args.root, args.manifest)))
    elif args.operation == 'apply':
        apply(args.source, args.target, args.backup)
        print('SOURCE_APPLIED')
    else:
        rollback(args.target, args.backup)
        print('SOURCE_ROLLBACK_OK')
