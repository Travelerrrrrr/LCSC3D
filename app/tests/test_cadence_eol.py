"""Cadence golden files and runtime scripts must keep their bytes on every platform."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
GIT = shutil.which('git')
LF_SPECS = ('*.il', '*.scr', 'app/tests/fixtures/cadence_capture', 'app/tests/fixtures/cadence_allegro')
BYTE_EXACT_SPECS = ('app/tests/fixtures/*.step',)


def git(*arguments, cwd=ROOT, check=True):
    result = subprocess.run([GIT, *arguments], cwd=cwd, capture_output=True, check=check)
    return result.stdout.decode('utf-8', 'replace')


def tracked(*specs):
    return [name for name in git('ls-files', '-z', '--', *specs).split('\0') if name]


@unittest.skipUnless(GIT and (ROOT / '.git').exists(), 'needs a Git checkout')
class CadenceEolTests(unittest.TestCase):
    def test_attributes_pin_cadence_files_to_lf(self):
        files = tracked(*LF_SPECS)
        self.assertTrue(files)
        for line in git('check-attr', 'text', 'eol', '--', *files).splitlines():
            name, attribute, value = line.split(': ', 2)
            self.assertEqual(value, 'set' if attribute == 'text' else 'lf', line)

    def test_attributes_never_convert_hashed_step_fixtures(self):
        files = tracked(*BYTE_EXACT_SPECS)
        self.assertTrue(files)
        for line in git('check-attr', 'text', '--', *files).splitlines():
            self.assertTrue(line.endswith(': unset'), line)

    def test_checked_out_files_have_no_carriage_returns(self):
        # A CRLF here is what made golden and runtime SHA-256 checks fail on Windows runners.
        for name in tracked(*LF_SPECS, *BYTE_EXACT_SPECS):
            with self.subTest(file=name):
                self.assertNotIn(b'\r', (ROOT / name).read_bytes())

    def test_crlf_checkout_keeps_cadence_bytes(self):
        files = tracked(*LF_SPECS, *BYTE_EXACT_SPECS)
        with tempfile.TemporaryDirectory() as scratch:
            clone = Path(scratch)
            git('init', '-q', cwd=clone)
            shutil.copy2(ROOT / '.gitattributes', clone / '.gitattributes')
            expected = {}
            for name in [*files, 'control/plain.txt']:
                target = clone / name
                target.parent.mkdir(parents=True, exist_ok=True)
                source = ROOT / name
                target.write_bytes(source.read_bytes() if source.exists() else b'one\ntwo\n')
                expected[name] = target.read_bytes()
            git('add', '-A', cwd=clone)
            git('-c', 'user.name=t', '-c', 'user.email=t@example.com', 'commit', '-q', '-m', 'seed', cwd=clone)
            for name in expected:
                (clone / name).unlink()
            git('-c', 'core.autocrlf=true', 'checkout', '-q', '--', '.', cwd=clone)
            # The control proves the simulated Windows checkout really converts ordinary text.
            self.assertEqual((clone / 'control/plain.txt').read_bytes(), b'one\r\ntwo\r\n')
            for name in files:
                with self.subTest(file=name):
                    self.assertEqual((clone / name).read_bytes(), expected[name])


if __name__ == '__main__':
    unittest.main()
