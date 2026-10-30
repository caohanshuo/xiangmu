"""Run via remote python stdin; reads files and probes GET endpoints only."""
import hashlib
import json
from pathlib import Path
import subprocess
import urllib.request
import urllib.error
import datetime
import gzip
import sqlite3
import re

ROOT = Path('/home/ubuntu/wine')
def command(args):
    p = subprocess.run(args, capture_output=True, text=True, timeout=15)
    return {'code': p.returncode, 'output': p.stdout.strip(), 'error': p.stderr.strip()}

result = {'utc': datetime.datetime.now(datetime.timezone.utc).isoformat()}
result['services'] = command(['systemctl', 'show', 'wine', 'winesys', 'nginx',
    '-p', 'Id', '-p', 'ActiveState', '-p', 'MainPID', '-p', 'FragmentPath', '-p', 'ActiveEnterTimestamp'])
result['backup_timer'] = command(['systemctl', 'list-timers', 'wine-backup.timer', '--no-pager'])
result['backup_service'] = command(['systemctl', 'show', 'wine-backup.service',
    '-p', 'Result', '-p', 'ExecMainStatus', '-p', 'ExecMainExitTimestamp', '-p', 'ExecStart', '-p', 'FragmentPath'])
result['hashes'] = {}
for name in ['app.py', 'config.py', 'db.py', 'models.py', 'tenants.py', 'requirements.txt', 'start.sh', 'migrate_to_db.py', 'migrate_add_inventory.py']:
    p = ROOT / name
    result['hashes'][name] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
for directory in ('templates', 'static', 'store', 'ops', 'tests'):
    for p in sorted((ROOT / directory).rglob('*')):
        if p.is_file() and '__pycache__' not in p.parts:
            result['hashes'][p.relative_to(ROOT).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
result['process_environment'] = []
for proc in Path('/proc').iterdir():
    if not proc.name.isdigit():
        continue
    try:
        cmd = (proc / 'cmdline').read_bytes().replace(b'\0', b' ')
        if b'gunicorn' not in cmd or b'/home/ubuntu/wine' not in cmd:
            continue
        env = dict(item.split(b'=', 1) for item in (proc / 'environ').read_bytes().split(b'\0') if b'=' in item)
        allowed = ('STORAGE_MODE', 'STORAGE_FALLBACK', 'DEPLOY_GUARD', 'OWNER_DATABASE',
                   'TENANT_DATABASE_DIR', 'DEFAULT_STORE_DATABASE', 'SESSION_COOKIE_SECURE')
        result['process_environment'].append({'pid': proc.name,
            'environment': {k: env.get(k.encode(), b'<unset>').decode() for k in allowed}})
    except (PermissionError, ProcessLookupError, FileNotFoundError):
        pass
result['http'] = []
for base in ('http://127.0.0.1:5000', 'http://62.234.20.43'):
    for route in ('/', '/admin/login', '/admin/register', '/s/main', '/static/style.css?v=40'):
        try:
            with urllib.request.urlopen(base + route, timeout=12) as response:
                body = response.read()
                result['http'].append({'url': base + route, 'status': response.status,
                    'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest(),
                    'style_v40': b'style.css?v=40' in body})
        except Exception as exc:
            result['http'].append({'url': base + route, 'error': str(exc)})
backups = Path('/home/ubuntu/wine_backups')
result['recent_backups'] = [{'name': str(p.relative_to(backups)), 'bytes': p.stat().st_size,
    'mtime_utc': datetime.datetime.fromtimestamp(p.stat().st_mtime, datetime.timezone.utc).isoformat()}
    for p in sorted((p for p in backups.rglob('*') if p.is_file()),
                    key=lambda p: p.stat().st_mtime, reverse=True)[:12]] if backups.exists() else []
manifests = sorted(backups.rglob('manifest-*.json'), key=lambda p: p.stat().st_mtime, reverse=True) if backups.exists() else []
result['latest_manifest'] = None
result['normalized_hashes'] = {}
for name in result['hashes']:
    p = ROOT / name
    if p.is_file() and p.suffix in ('.py', '.html', '.css', '.js', '.sh', '.txt', '.conf', '.service', '.timer'):
        result['normalized_hashes'][name] = hashlib.sha256(p.read_bytes().replace(b'\r\n', b'\n')).hexdigest()
installed = Path('/usr/local/sbin/wine-backup')
if not installed.exists():
    match = re.search(r'path=([^ ;]+)', result['backup_service']['output'])
    if match:
        installed = Path(match.group(1))
if installed.exists():
    text = installed.read_text()
    result['installed_backup'] = {'path': str(installed), 'sha256': hashlib.sha256(installed.read_bytes()).hexdigest(),
        'mentions_registry': 'owners' in text, 'mentions_tenants': 'tenants' in text,
        'mentions_manifest': 'manifest' in text, 'uses_sqlite_backup_api': '.backup(' in text,
        'source': text}
daily = sorted((backups / 'daily').glob('*.sqlite.gz'), key=lambda p: p.stat().st_mtime, reverse=True)
if daily:
    connection = sqlite3.connect(':memory:')
    try:
        image = bytearray(gzip.decompress(daily[0].read_bytes()))
        # Serialized backup has no companion WAL; switch only the in-memory
        # image to rollback journal format, as required by SQLite deserialize.
        image[18:20] = b'\x01\x01'
        connection.deserialize(bytes(image))
        result['latest_backup_memory_restore'] = {'file': daily[0].name,
            'method': 'in-memory deserialize; WAL header bytes normalized on memory copy only',
            'integrity': connection.execute('PRAGMA integrity_check').fetchall()}
    except Exception as exc:
        result['latest_backup_memory_restore'] = {'error': str(exc)}
    finally:
        connection.close()
if manifests:
    manifest = manifests[0]
    rows = json.loads(manifest.read_text())
    result['latest_manifest'] = {'path': str(manifest), 'entries': len(rows), 'hash_checks': []}
    for row in rows:
        p = manifest.parent / row['backup']
        result['latest_manifest']['hash_checks'].append({'backup': p.name, 'valid': p.is_file()
            and hashlib.sha256(p.read_bytes()).hexdigest() == row['sha256']})
print(json.dumps(result, ensure_ascii=False, indent=2))
