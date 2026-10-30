"""Install only backup tooling; preserve application code and live databases."""
import datetime
import json
from pathlib import Path
import shutil
import subprocess

stage = Path(__file__).resolve().parents[1]
stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
rollback = Path('/home/ubuntu/wine_backups') / ('backup-tool-before-' + stamp)
rollback.mkdir(mode=0o700)

def run(args):
    p = subprocess.run(args, capture_output=True, text=True, timeout=180)
    if p.returncode:
        raise RuntimeError('Command failed: ' + ' '.join(args[:3]) + '\n' + p.stderr[-2000:])
    return p.stdout.strip()

run(['bash', '-n', str(stage / 'ops/wine-backup.sh')])
managed = [('/usr/local/sbin/wine-backup.sh', 'ops/wine-backup.sh', '755'),
           ('/etc/systemd/system/wine-backup.service', 'ops/wine-backup.service', '644'),
           ('/etc/systemd/system/wine-backup.timer', 'ops/wine-backup.timer', '644')]
for index, (target, source, mode) in enumerate(managed):
    if Path(target).exists():
        shutil.copy2(target, rollback / str(index))
try:
    for target, source, mode in managed:
        run(['sudo', '-n', 'install', '-m', mode, str(stage / source), target])
    run(['sudo', '-n', 'systemctl', 'daemon-reload'])
    run(['sudo', '-n', 'systemctl', 'enable', '--now', 'wine-backup.timer'])
    run(['sudo', '-n', 'systemctl', 'start', 'wine-backup.service'])
    result = run(['systemctl', 'show', 'wine-backup.service', '-p', 'Result', '-p', 'ExecMainStatus'])
    assert 'Result=success' in result and 'ExecMainStatus=0' in result, result
    manifests = sorted(Path('/home/ubuntu/wine_backups/daily').glob('manifest-*.json'), key=lambda p: p.stat().st_mtime)
    assert manifests, 'No complete multi-store manifest was created'
    manifest = manifests[-1]
    clone = Path('/home/ubuntu/wine_backups/recovery-drills') / stamp
    restored = run(['/home/ubuntu/wine/venv/bin/python', str(stage / 'ops/restore_backup.py'),
                    str(manifest), '--restore-dir', str(clone)])
    print(restored)
    print('BACKUP_INSTALL_OK', json.dumps({'manifest': str(manifest), 'tool_rollback': str(rollback),
        'files': len(json.loads(manifest.read_text())), 'service': result,
        'timer': run(['systemctl', 'is-active', 'wine-backup.timer']),
        'application': run(['systemctl', 'is-active', 'wine'])}))
except Exception:
    for index, (target, source, mode) in enumerate(managed):
        saved = rollback / str(index)
        if saved.exists():
            run(['sudo', '-n', 'install', '-m', mode, str(saved), target])
    run(['sudo', '-n', 'systemctl', 'daemon-reload'])
    print('BACKUP_TOOL_ROLLED_BACK', str(rollback))
    raise
