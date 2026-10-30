"""Build a remote backup acceptance task without customer-session credentials."""
import json
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
directory = root / 'docs/qa-ten-clients-2026-10-25'
state = json.loads((directory / 'state.private.json').read_text(encoding='utf-8'))
assert 'verified' in state['phases']
expected = {key: state[key] for key in ('slug', 'products', 'clients')}
(root / 'qa-expected.json').write_text(json.dumps(expected, ensure_ascii=False), encoding='utf-8')
subprocess.run([sys.executable, str(root / 'ops/build_cloud_task.py'), 'ops/qa_verify_backup_cloud.py',
    'qa-verify-' + state['slug'], 'ops/qa_verify_backup_cloud.py', 'qa-expected.json'], check=True)
