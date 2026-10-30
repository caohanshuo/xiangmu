"""Build the explicit source manifest; never include data, credentials or venv."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
names = ['app.py', 'config.py', 'db.py', 'models.py', 'tenants.py', 'requirements.txt',
         'start.sh', 'migrate_to_db.py', 'migrate_add_inventory.py']
for folder, pattern in [('templates', '*.html'), ('store', '*.py'), ('tests', '*.py')]:
    names.extend(p.relative_to(root).as_posix() for p in sorted((root / folder).glob(pattern)))
names.extend('static/' + name for name in ['style.css', 'ai_fab.js', 'region-picker.js',
    'regions.json', 'regions-supplement.json', 'regions-LICENSE.txt', 'regions-SOURCES.md'])
names.extend('ops/' + name for name in ['deploy-release.sh', 'release_files.py',
    'wine-backup.sh', 'wine-backup.service', 'wine-backup.timer', 'restore_backup.py',
    'verify_local_isolated.py'])
manifest = {name: hashlib.sha256((root / name).read_bytes().replace(b'\r\n', b'\n')).hexdigest()
            for name in names}
(root / 'release-manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
subprocess.run([sys.executable, str(root / 'ops/build_cloud_task.py'), 'ops/publish_cloud.py',
                sys.argv[1], *names, 'release-manifest.json', 'ops/publish_cloud.py'], check=True)
print('MANAGED_FILES', len(manifest))
