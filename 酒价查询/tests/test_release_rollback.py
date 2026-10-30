import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('release_files', Path(__file__).resolve().parents[1] / 'ops/release_files.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class ReleaseRollbackTests(unittest.TestCase):
    def fixture(self, root):
        source, target, backup = (root / name for name in ('source', 'target', 'backup'))
        source.mkdir(); target.mkdir()
        (source / 'static').mkdir()
        (source / 'app.py').write_text('new application')
        (source / 'static/regions.json').write_text('{"new": []}')
        (source / 'release-manifest.json').write_text(json.dumps({
            name: hashlib.sha256((source / name).read_bytes()).hexdigest()
            for name in ('app.py', 'static/regions.json')}))
        (target / 'app.py').write_text('old application')
        (target / 'wine_shop.db').write_bytes(b'database sentinel')
        (target / '.env').write_text('configuration sentinel')
        return source, target, backup

    def test_source_rollback_preserves_database_and_configuration(self):
        with tempfile.TemporaryDirectory() as temp:
            source, target, backup = self.fixture(Path(temp))
            release.apply(source, target, backup)
            self.assertEqual((target / 'app.py').read_text(), 'new application')
            self.assertTrue((target / 'static/regions.json').exists())
            release.rollback(target, backup)
            self.assertEqual((target / 'app.py').read_text(), 'old application')
            self.assertFalse((target / 'static/regions.json').exists())
            self.assertEqual((target / 'wine_shop.db').read_bytes(), b'database sentinel')
            self.assertEqual((target / '.env').read_text(), 'configuration sentinel')

    def test_interrupted_copy_can_restore_complete_old_version(self):
        with tempfile.TemporaryDirectory() as temp:
            source, target, backup = self.fixture(Path(temp))
            original = release.replace
            count = 0
            def fail_second(src, dst):
                nonlocal count
                count += 1
                if count == 2:
                    raise OSError('simulated disk failure')
                original(src, dst)
            with mock.patch.object(release, 'replace', side_effect=fail_second):
                with self.assertRaises(OSError):
                    release.apply(source, target, backup)
            release.rollback(target, backup)
            self.assertEqual((target / 'app.py').read_text(), 'old application')
            self.assertFalse((target / 'static/regions.json').exists())

    def test_tampered_source_rejected_before_live_files_change(self):
        with tempfile.TemporaryDirectory() as temp:
            source, target, backup = self.fixture(Path(temp))
            (source / 'app.py').write_text('tampered')
            with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                release.apply(source, target, backup)
            self.assertEqual((target / 'app.py').read_text(), 'old application')
            self.assertFalse(backup.exists())
