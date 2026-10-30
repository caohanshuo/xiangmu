"""Exercise the production backup payload exclusively against temporary stores."""
import gzip
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


class BackupRestoreTests(unittest.TestCase):
    def test_registered_custom_paths_and_restore(self):
        script = (Path(__file__).resolve().parents[1] / "ops/wine-backup.sh").read_text()
        payload = script.split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = root / "owners.db"
            with sqlite3.connect(registry) as conn:
                conn.execute("CREATE TABLE owners (db_path TEXT)")
                for name in ("alpha", "beta"):
                    directory = root / name
                    directory.mkdir()
                    path = directory / "same.db"
                    with sqlite3.connect(path) as shop:
                        shop.execute("CREATE TABLE orders (name TEXT)")
                        shop.execute("INSERT INTO orders VALUES (?)", (name,))
                    shop.close()
                    conn.execute("INSERT INTO owners VALUES (?)", (str(path),))
            conn.close()
            env = dict(os.environ, OWNER_DATABASE=str(registry), BACKUP_DIR=temp, STAMP="test",
                       DEFAULT_STORE_DATABASE=str(root / 'alpha/same.db'))
            result = subprocess.run([sys.executable, "-c", payload], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count("RESTORE_VERIFIED"), 3)
            files = sorted(root.glob("*.gz"))
            self.assertEqual(len(files), 3)
            manifests = list(root.glob("manifest-*.json"))
            self.assertEqual(len(manifests), 1)
            entries = json.loads(manifests[0].read_text(encoding="utf-8"))
            self.assertEqual(len(entries), 3)
            self.assertTrue(all(len(row["sha256"]) == 64 for row in entries))
            values = []
            for index, path in enumerate(files[1:]):
                restored = root / f"restored-{index}.db"
                restored.write_bytes(gzip.decompress(path.read_bytes()))
                with sqlite3.connect(restored) as conn:
                    values.append(conn.execute("SELECT name FROM orders").fetchone()[0])
                conn.close()
            self.assertEqual(values, ["alpha", "beta"])
            restore = (Path(__file__).resolve().parents[1] / 'ops/restore_backup.py')
            clone_dir = root / 'recovery-drill'
            restored = subprocess.run([sys.executable, str(restore), str(manifests[0]),
                '--restore-dir', str(clone_dir)], capture_output=True, text=True)
            self.assertEqual(restored.returncode, 0, restored.stderr)
            summary = json.loads(restored.stdout)
            self.assertEqual(summary['registered_stores'], 2)
            with sqlite3.connect(summary['clone_registry']) as cloned_registry:
                cloned_paths = [row[0] for row in cloned_registry.execute('SELECT db_path FROM owners')]
            cloned_registry.close()
            for clone in cloned_paths:
                self.assertEqual(Path(clone).parent, clone_dir)
                with sqlite3.connect(clone) as connection:
                    self.assertIn(connection.execute('SELECT name FROM orders').fetchone()[0], ('alpha', 'beta'))
                connection.close()
            original_manifest = manifests[0].read_bytes()
            (root / "alpha/same.db").unlink()
            env['STAMP'] = 'missing-store'
            failure = subprocess.run([sys.executable, "-c", payload], env=env, capture_output=True, text=True)
            self.assertNotEqual(failure.returncode, 0)
            self.assertIn("Registered database missing", failure.stderr)
            self.assertEqual(manifests[0].read_bytes(), original_manifest)
            self.assertFalse((root / 'manifest-missing-store.json').exists())
            # A corrupted compressed member must be rejected before restoration.
            files[0].write_bytes(files[0].read_bytes() + b'tampered')
            rejected_dir = root / 'rejected-restore'
            rejected = subprocess.run([sys.executable, str(restore), str(manifests[0]),
                '--restore-dir', str(rejected_dir)], capture_output=True, text=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn('checksum mismatch', rejected.stderr)
            self.assertFalse(rejected_dir.exists())
