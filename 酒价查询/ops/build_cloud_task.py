"""Create an inline, checksummed source-only task for the existing SSH channel."""
import base64
import hashlib
import json
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[1]
entry = sys.argv[1]
names = sys.argv[3:]
payload = {name: base64.b64encode((root / name).read_bytes().replace(b'\r\n', b'\n')).decode()
           for name in names}
digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
program = '''import base64, hashlib, json, pathlib, runpy
payload = json.loads(%r)
assert hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest() == %r
stage = pathlib.Path('/home/ubuntu/wine_releases') / %r
stage.mkdir(parents=True, exist_ok=False, mode=0o700)
for name, encoded in payload.items():
    path = pathlib.PurePosixPath(name)
    assert not path.is_absolute() and '..' not in path.parts
    destination = stage / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(base64.b64decode(encoded))
    destination.chmod(0o600)
runpy.run_path(str(stage / %r), run_name='__main__')
''' % (json.dumps(payload), digest, sys.argv[2], entry)
output = root / 'ops' / 'cloud-task.generated.py'
output.write_text(program, encoding='utf-8')
print('TASK', output, 'SOURCE_FILES', len(names), 'SHA256', digest)
