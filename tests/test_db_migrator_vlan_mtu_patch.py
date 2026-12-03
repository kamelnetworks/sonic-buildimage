"""Check the carried db_migrator VLAN mtu clamp (#174) against the pin.

The patch must stay in the series, apply on top of the earlier patches, call
the clamp from common_migration_ops (which runs on every migration) and leave
upstream's CURRENT_VERSION alone, so that a config migrated by this fork never
records a database version upstream doesn't know.

The clamp is also exercised here with a VLAN saved at 9216, the largest value
sonic-vlan.yang used to allow, plus one just above the new 9100 cap. The
sonic-utilities test class and fixtures added by the patch run in the wheel
build; they need swsscommon, which this hardware-free test does not.
"""
import ast
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import types
import unittest


ROOT = Path(__file__).resolve().parents[1]
PATCH_DIR = ROOT / 'src/sonic-utilities.patch'
SUBMODULE = ROOT / 'src/sonic-utilities'
PATCH = '0006-db_migrator-clamp-VLAN-mtu-to-9100.patch'
SCRIPT = 'scripts/db_migrator.py'
TEST = 'tests/db_migrator_test.py'
FIXTURE = 'tests/db_migrator_input/config_db/vlan_mtu_input.json'


def run(args, cwd):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True)


def series():
    return [line.split('#', 1)[0].strip()
            for line in (PATCH_DIR / 'series').read_text().splitlines()
            if line.split('#', 1)[0].strip()]


def method(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f'{name} not found in {SCRIPT}')


def calls(function):
    return {node.func.attr for node in ast.walk(function)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}


def current_version(source):
    for node in ast.walk(method(ast.parse(source), '__init__')):
        if (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Attribute)
                and node.targets[0].attr == 'CURRENT_VERSION'):
            return node.value.value
    raise AssertionError('CURRENT_VERSION not set')


class FakeConfigDB:
    CONFIG_DB = 'CONFIG_DB'

    def __init__(self, table):
        self.table = table
        self.writes = []

    def get_table(self, name):
        assert name == 'VLAN', name
        return {key: dict(value) for key, value in self.table.items()}

    def set(self, db, key, field, value):
        assert db == self.CONFIG_DB, db
        _, vlan = key.split('|', 1)
        self.writes.append(('VLAN', vlan, {field: value}))
        self.table.setdefault(vlan, {})[field] = value


class FakeLog:
    def __init__(self):
        self.notices = []

    def log_notice(self, message):
        self.notices.append(message)


class DbMigratorVlanMtuPatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (SUBMODULE / 'setup.py').is_file():
            raise unittest.SkipTest('initialise src/sonic-utilities before running this test')
        pin = run(['git', 'rev-parse', 'HEAD:src/sonic-utilities'], ROOT).stdout.strip()
        actual = run(['git', 'rev-parse', 'HEAD'], SUBMODULE).stdout.strip()
        assert actual == pin, 'sonic-utilities checkout differs from the pin'
        archive = run(['git', 'archive', '--format=tar', 'HEAD'], SUBMODULE).stdout
        with tempfile.TemporaryDirectory(prefix='db-migrator-vlan-quilt-') as temporary:
            with tarfile.open(fileobj=io.BytesIO(archive)) as source:
                source.extractall(temporary, filter='data')
            cls.original = (Path(temporary) / SCRIPT).read_text()
            for name in series():
                result = subprocess.run(
                    ['git', 'apply', '--whitespace=nowarn', str(PATCH_DIR / name)],
                    cwd=temporary, capture_output=True, text=True)
                assert result.returncode == 0, f'{name}: {result.stderr}'
            cls.patched = (Path(temporary) / SCRIPT).read_text()
            cls.patched_test = (Path(temporary) / TEST).read_text()
            fixture = Path(temporary) / FIXTURE
            cls.fixture = json.loads(fixture.read_text()) if fixture.is_file() else None

    def test_patch_is_in_series(self):
        self.assertIn(PATCH, series())

    def test_cleanup_runs_on_every_migration(self):
        tree = ast.parse(self.patched)
        self.assertIn('migrate_vlan_mtu', calls(method(tree, 'common_migration_ops')))
        cleanup = method(tree, 'migrate_vlan_mtu')
        self.assertIn('set', calls(cleanup))
        self.assertIn('log_notice', calls(cleanup))
        self.assertTrue(self.fixture, 'the sonic-utilities test fixture is missing')
        self.assertIn('class TestVlanMtuMigrator', self.patched_test)

    def test_no_fork_only_database_version(self):
        self.assertEqual(current_version(self.patched), current_version(self.original))

    def run_clamp(self, table):
        node = method(ast.parse(self.patched), 'migrate_vlan_mtu')
        namespace = {'log': FakeLog()}
        exec(compile(ast.Module(body=[node], type_ignores=[]), SCRIPT, 'exec'), namespace)
        config_db = FakeConfigDB(table)
        namespace['migrate_vlan_mtu'](types.SimpleNamespace(configDB=config_db))
        return config_db, namespace['log']

    def test_saved_vlan_mtu_9216_is_clamped_and_logged(self):
        config_db, log = self.run_clamp({
            'Vlan100': {'vlanid': '100', 'mtu': '9216'},
            'Vlan200': {'vlanid': '200', 'mtu': '9000'},
            'Vlan300': {'vlanid': '300'},
            'Vlan400': {'vlanid': '400', 'mtu': '9101'},
        })
        self.assertEqual([(table, key) for table, key, _ in config_db.writes],
                         [('VLAN', 'Vlan100'), ('VLAN', 'Vlan400')])
        self.assertEqual({key: entry['mtu'] for _, key, entry in config_db.writes},
                         {'Vlan100': '9100', 'Vlan400': '9100'})
        self.assertEqual(log.notices,
                         ['Clamped VLAN Vlan100 mtu 9216 to 9100',
                          'Clamped VLAN Vlan400 mtu 9101 to 9100'])

    def test_clamp_is_idempotent_and_leaves_other_values_alone(self):
        table = {
            'Vlan100': {'vlanid': '100', 'mtu': '9216'},
            'Vlan200': {'vlanid': '200', 'mtu': '9000'},
            'Vlan300': {'vlanid': '300'},
            'Vlan500': {'vlanid': '500', 'mtu': 'not-a-number'},
        }
        node = method(ast.parse(self.patched), 'migrate_vlan_mtu')
        namespace = {'log': FakeLog()}
        exec(compile(ast.Module(body=[node], type_ignores=[]), SCRIPT, 'exec'), namespace)
        config_db = FakeConfigDB(table)
        migrator = types.SimpleNamespace(configDB=config_db)
        namespace['migrate_vlan_mtu'](migrator)
        self.assertEqual(len(config_db.writes), 1)
        # The method must not rewrite entries that are already valid.
        self.assertNotIn('Vlan200', [key for _, key, _ in config_db.writes])
        self.assertNotIn('Vlan300', [key for _, key, _ in config_db.writes])
        self.assertNotIn('Vlan500', [key for _, key, _ in config_db.writes])
        # A second run sees 9100 and writes and logs nothing.
        namespace['migrate_vlan_mtu'](migrator)
        self.assertEqual(len(config_db.writes), 1)
        self.assertEqual(namespace['log'].notices, ['Clamped VLAN Vlan100 mtu 9216 to 9100'])


if __name__ == '__main__':
    unittest.main()
