"""Build integrity contracts; no network or package installation in these tests."""
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('build_dependencies', ROOT / 'backend/build_dependencies.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class DependencyBuildTests(unittest.TestCase):
    def run_installer(self, returns):
        commands, directories = [], []
        results = iter(returns)
        def run(command, **kwargs):
            commands.append((command, kwargs))
            if 'download' in command:
                directory = Path(command[command.index('--dest') + 1])
                self.assertTrue(directory.is_dir())
                self.assertEqual(list(directory.iterdir()), [])
                (directory / 'partial-or-complete.whl').write_text('fixture')
                directories.append(directory)
            outcome = next(results)
            if isinstance(outcome, Exception): raise outcome
            return SimpleNamespace(returncode=outcome)
        with tempfile.TemporaryDirectory() as temp:
            lock = Path(temp) / 'requirements.lock'
            lock.write_text('fixture==1 --hash=sha256:' + 'a' * 64)
            with patch.dict(os.environ, {'PIP_TRUSTED_HOST': 'unsafe.invalid', 'PIP_EXTRA_INDEX_URL': 'https://unsafe.invalid/simple'}):
                code = installer.install_dependencies(lock, runner=run, pause=lambda seconds: None)
        self.assertTrue(all(not path.exists() for path in directories))
        self.assertEqual(len(set(directories)), len(directories), 'Every retry must use a clean download directory')
        for command, kwargs in commands:
            env = kwargs['env']
            self.assertEqual(env['PIP_CONFIG_FILE'], os.devnull)
            self.assertNotIn('PIP_TRUSTED_HOST', env)
            self.assertNotIn('PIP_EXTRA_INDEX_URL', env)
            self.assertNotIn('--trusted-host', command)
            if 'download' in command or 'install' in command:
                self.assertIn('--require-hashes', command)
                self.assertIn('--only-binary=:all:', command)
                self.assertIn('--no-cache-dir', command)
        return code, [command for command, _ in commands]

    def test_verified_download_then_offline_install_and_check(self):
        code, commands = self.run_installer([0, 0, 0])
        self.assertEqual(code, 0)
        self.assertIn('download', commands[0])
        self.assertEqual(commands[0][commands[0].index('--index-url') + 1], 'https://pypi.org/simple')
        self.assertIn('install', commands[1])
        self.assertIn('--no-index', commands[1])
        self.assertIn('--find-links', commands[1])
        self.assertEqual(commands[2][-1], 'check')

    def test_integrity_failure_retries_without_weakening_hashes(self):
        code, commands = self.run_installer([1, 1, 0, 0, 0])
        self.assertEqual(code, 0)
        self.assertEqual(sum('download' in command for command in commands), 3)
        self.assertEqual(sum('install' in command for command in commands), 1)

    def test_persistent_download_failure_never_installs(self):
        code, commands = self.run_installer([1, 1, 7])
        self.assertEqual(code, 7)
        self.assertEqual(len(commands), 3)
        self.assertTrue(all('install' not in command for command in commands))

    def test_network_timeout_starts_a_clean_verified_download(self):
        code, commands = self.run_installer([subprocess.TimeoutExpired('pip', 420), 0, 0, 0])
        self.assertEqual(code, 0)
        self.assertEqual(sum('download' in command for command in commands), 2)

    def test_failed_offline_install_or_dependency_check_is_not_hidden(self):
        self.assertEqual(self.run_installer([0, 9])[0], 9)
        self.assertEqual(self.run_installer([0, 0, 3])[0], 3)

    def test_production_lock_pins_and_hashes_every_requirement(self):
        content = (ROOT / 'backend/requirements.lock').read_text()
        packages = set()
        for entry in content.replace('\\\n', ' ').splitlines():
            entry = entry.strip()
            if not entry or entry.startswith('#'): continue
            match = re.match(r'^([\w.-]+)==([^\s;]+)', entry)
            self.assertIsNotNone(match, entry)
            packages.add(match[1].lower().replace('_', '-'))
            self.assertRegex(entry, r'--hash=sha256:[a-f0-9]{64}')
            self.assertNotRegex(entry, r'https?://|--trusted-host|--extra-index-url')
        for entry in (ROOT / 'backend/requirements.txt').read_text().splitlines():
            if entry.strip() and not entry.startswith('#'):
                name = re.split(r'[<>=!~;\[]', entry)[0].lower().replace('_', '-')
                self.assertIn(name, packages)
        docker = (ROOT / 'backend/Dockerfile').read_text()
        self.assertIn('COPY requirements.lock build_dependencies.py ./', docker)
        self.assertIn('RUN python build_dependencies.py requirements.lock', docker)
        self.assertNotIn('pip install --no-cache-dir -r requirements.txt', docker)
