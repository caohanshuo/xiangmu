"""Run existing regression tests without opening production data for writing."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

def snapshot():
    files = list(ROOT.glob('*.json')) + list(ROOT.glob('*.db*'))
    files += list((ROOT / 'tenants').rglob('*'))
    return {str(p.relative_to(ROOT)): (p.stat().st_size, p.stat().st_mtime_ns,
            hashlib.sha256(p.read_bytes()).hexdigest()) for p in files if p.is_file()}

before = snapshot()
with tempfile.TemporaryDirectory(prefix='wine-isolated-') as temporary:
    temp = Path(temporary)
    os.environ.update(STORAGE_MODE='json', LOAD_DEMO_DATA='0', DEPLOY_GUARD='0',
        OWNER_DATABASE=str(temp / 'owners.db'),
        TENANT_DATABASE_DIR=str(temp / 'tenants'),
        DEFAULT_STORE_DATABASE=str(temp / 'main.db'),
        DATABASE_URL='sqlite:///' + (temp / 'main.db').as_posix())
    import store
    store.set_base_dir(str(temp))
    import app
    store.ensure_seed(app._seed_wines(), app._seed_staff())
    suite = unittest.defaultTestLoader.discover(str(ROOT / 'tests'))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    smoke = {}
    client = app.app.test_client()
    for route in ('/', '/admin/login', '/admin/register', '/static/style.css'):
        smoke[route] = client.get(route).status_code
    client.get('/login')
    with client.session_transaction() as session:
        session['admin'] = 1
    for route in ('/admin', '/sale/drafts'):
        response = client.get(route)
        smoke[route] = {'status': response.status_code,
                        'admin_shell': 'aside-nav' in response.get_data(as_text=True)}
    import db
    db.configure(None)
after = snapshot()
changed = [name for name in sorted(before.keys() | after.keys()) if before.get(name) != after.get(name)]
print('SMOKE', json.dumps(smoke, ensure_ascii=False))
print('BUSINESS_DATA_CHANGED', json.dumps(changed, ensure_ascii=False))
print('RESULT', json.dumps({'tests': result.testsRun, 'failures': len(result.failures),
    'errors': len(result.errors), 'data_unchanged': not changed}))
sys.exit(0 if result.wasSuccessful() and not changed and all(
    v == 200 if isinstance(v, int) else v['status'] == 200 and v['admin_shell']
    for v in smoke.values()) else 1)
