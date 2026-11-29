import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path('scripts/ci_docs_only.py')
sys.path.insert(0, str(ROOT / 'scripts'))
from ci_docs_only import is_docs_only


class DocsOnlyPathTests(unittest.TestCase):
    def test_docs_only_paths(self):
        for paths in (
            ['docs/x.md'],
            ['docs/releases/v1.md'],
            ['README.md'],
            ['docs/x.md', 'docs/releases/v1.md', 'README.md', 'CONTRIBUTING.md'],
        ):
            with self.subTest(paths=paths):
                self.assertTrue(is_docs_only(paths))

    def test_full_check_paths(self):
        for paths in (
            ['docs/images/a.png'],
            ['docs/images/sponsorship/x.png'],
            ['docs/images/example.md'],
            ['docs/x.txt'],
            ['app/main.py'],
            ['scripts/a.py'],
            ['.github/workflows/windows.yml'],
            ['app/requirements.txt'],
            ['app/LCSC3D.spec'],
            ['.gitignore'],
            ['.gitattributes'],
            ['.mcp.json'],
            ['LICENSE'],
            ['app/README.md'],
            ['sub/README.md'],
            ['README.MD'],
            [],
            ['../x.md'],
            ['docs/../x.md'],
            ['/x.md'],
            [''],
            ['docs/x.md', 'app/main.py'],
        ):
            with self.subTest(paths=paths):
                self.assertFalse(is_docs_only(paths))


class DocsOnlyCLITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(self.root.parent))
        (self.root / SCRIPT).parent.mkdir()
        shutil.copyfile(ROOT / SCRIPT, self.root / SCRIPT)

        self.git('init', '-q', '-b', 'base')
        self.git('config', 'core.autocrlf', 'false')
        self.git('config', 'core.hooksPath', 'no-hooks')
        self.git('config', 'user.name', 'CI docs-only test')
        self.git('config', 'user.email', 'docs-only-test@example.invalid')
        self.git('config', 'commit.gpgsign', 'false')
        self.write_file('README.md', '# Project\n')
        self.write_file('app/x.py', 'x = 1\n')
        self.commit('Base')
        self.git('checkout', '-qb', 'pr')

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.root, env=self.env)

    def write_file(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode('utf-8'))

    def commit(self, message):
        self.git('add', '--all')
        self.git('commit', '--allow-empty', '-qm', message)

    def merge_pr(self):
        self.git('checkout', '-q', 'base')
        self.git('merge', '--no-ff', '-qm', 'Merge PR', 'pr')
        self.git('checkout', '-q', '--detach', 'HEAD')

    def assert_scope(self, expected, event='pull_request'):
        output = self.root / 'github-output.txt'
        output.write_bytes(b'existing=value\n')
        result = subprocess.run(
            [sys.executable, str(self.root / SCRIPT), '--event', event, '--github-output', str(output)],
            cwd=self.root, env=self.env, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.read_text(encoding='utf-8').splitlines(), ['existing=value', expected])
        self.assertIn(expected.encode('ascii'), result.stdout)
        return result.stdout

    def test_docs_only_merge(self):
        self.write_file('docs/guide.md', '# Guide\n')
        self.write_file('README.md', '# Updated project\n')
        self.commit('Update docs')
        self.merge_pr()
        stdout = self.assert_scope('docs_only=true')
        self.assertIn(b'docs/guide.md', stdout)
        self.assertIn(b'README.md', stdout)

    def test_mixed_merge(self):
        self.write_file('docs/guide.md', '# Guide\n')
        self.write_file('app/x.py', 'x = 2\n')
        self.commit('Update docs and code')
        self.merge_pr()
        self.assert_scope('docs_only=false')

    def test_code_renamed_to_docs(self):
        (self.root / 'docs').mkdir()
        self.git('mv', 'app/x.py', 'docs/x.md')
        self.commit('Move code into docs')
        self.merge_pr()
        stdout = self.assert_scope('docs_only=false')
        self.assertIn(b'app/x.py', stdout)
        self.assertIn(b'docs/x.md', stdout)

    def test_push_with_docs_only_merge(self):
        self.write_file('docs/guide.md', '# Guide\n')
        self.commit('Update docs')
        self.merge_pr()
        self.assert_scope('docs_only=false', event='push')

    def test_non_merge_head(self):
        self.write_file('README.md', '# Updated project\n')
        self.commit('Update docs')
        self.assert_scope('docs_only=false')

    def test_merge_with_no_changed_files(self):
        self.commit('Empty PR')
        self.merge_pr()
        stdout = self.assert_scope('docs_only=false')
        self.assertIn(b'No changed files', stdout)

    def test_git_failure(self):
        self.git('checkout', '-q', '--orphan', 'unborn')
        stdout = self.assert_scope('docs_only=false')
        self.assertIn(b'Could not list changed files', stdout)
