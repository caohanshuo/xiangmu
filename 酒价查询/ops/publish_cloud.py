"""Invoke the checked source release and record the actual deployed result."""
import json
from pathlib import Path
import subprocess
import re

stage = Path(__file__).resolve().parents[1]
for name in ('deploy-release.sh', 'wine-backup.sh'):
    subprocess.run(['bash', '-n', str(stage / 'ops' / name)], check=True)
result = subprocess.run(['bash', str(stage / 'ops/deploy-release.sh'), str(stage)],
                        capture_output=True, text=True, timeout=300)
log = Path('/home/ubuntu/wine_backups') / (stage.name + '.log')
log.write_text(result.stdout + '\n' + result.stderr)
log.chmod(0o600)
print(result.stdout)
print(result.stderr)
print('RELEASE_LOG', str(log))
if result.returncode:
    raise SystemExit(result.returncode)
print('PUBLISHED', json.dumps({'stage': str(stage), 'files': len(json.loads(
    (stage / 'release-manifest.json').read_text())), 'service': 'wine',
    'css': 'v' + re.search(r'style.css.*?\?v=(\d+)', (stage / 'templates/base.html').read_text()).group(1)}))
