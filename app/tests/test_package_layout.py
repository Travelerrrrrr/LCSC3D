"""Guard namespace imports and source resources after application reorganization."""
import ast
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(APP))
from lcsc3d.core.assets import SOURCE_APP_DIR, RESOURCE_ROOT
from lcsc3d.core.app_paths import temporary_directory


class PackageLayoutTests(unittest.TestCase):
    def test_root_contains_only_bootstrap_python_files_and_packages_use_explicit_imports(self):
        self.assertEqual({p.name for p in APP.glob('*.py')},{'main.py','launcher.py'})
        package=APP/'lcsc3d'
        modules={p.stem for p in package.rglob('*.py') if p.name!='__init__.py'}
        for source in package.rglob('*.py'):
            for node in ast.walk(ast.parse(source.read_text('utf-8'))):
                if isinstance(node,ast.ImportFrom):
                    self.assertNotIn(node.module,modules,(source,node.module))
                elif isinstance(node,ast.Import):
                    for alias in node.names:self.assertNotIn(alias.name,modules,(source,alias.name))

    def test_source_resources_resolve_from_any_working_directory(self):
        self.assertEqual(SOURCE_APP_DIR,APP)
        self.assertEqual(RESOURCE_ROOT,APP)
        for path in ('viewer.html','vector_viewer.html','assets/material-overrides.qss',
                     'assets/app.ico','licenses/THIRD-PARTY.md'):
            self.assertTrue((RESOURCE_ROOT/path).is_file(),path)
        from lcsc3d.ui.settings_ui import SPONSORSHIP_DIRECTORY
        self.assertTrue((SPONSORSHIP_DIRECTORY/'alipay.png').is_file())
        self.assertTrue((SPONSORSHIP_DIRECTORY/'wechat.png').is_file())

    def test_source_entry_starts_outside_repository_without_flat_module_search_paths(self):
        with tempfile.TemporaryDirectory(dir=temporary_directory()) as folder:
            result=subprocess.run([sys.executable,'-B',str(APP/'main.py'),'--help'],cwd=folder,
                stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr.decode('utf-8','replace'))
        self.assertIn(b'usage:',result.stdout)

    def test_spec_hiddenimports_cover_every_unreferenced_application_module(self):
        """verify_bundle scans every app/lcsc3d/*.py and requires it in the PYZ.

        PyInstaller only follows imports from launcher.py, so writers not yet
        wired into the backend must be listed in hiddenimports. This walks the
        same module set and import graph, without needing a frozen executable.
        """
        spec = APP / 'LCSC3D.spec'
        hidden = self._analysis_hiddenimports(spec)
        self.assertIn('zstandard.backend_c', hidden)
        sources = {self._module_name(path): path for path in sorted((APP / 'lcsc3d').rglob('*.py'))}
        for name in hidden:
            if name.startswith('lcsc3d.'):
                self.assertIn(name, sources, name)
        reachable = self._reachable(sources, [APP / 'launcher.py'] + [
            sources[name] for name in hidden if name in sources])
        missing = sorted(name for name in sources if name not in reachable)
        self.assertEqual(missing, [])

    def _analysis_hiddenimports(self, spec):
        for node in ast.walk(ast.parse(spec.read_text('utf-8'))):
            if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'Analysis':
                for keyword in node.keywords:
                    if keyword.arg == 'hiddenimports':
                        return [element.value for element in keyword.value.elts]
        self.fail(f'{spec.name} has no Analysis hiddenimports list')

    def _module_name(self, source):
        relative = source.relative_to(APP).with_suffix('')
        parts = relative.parts[:-1] if relative.name == '__init__' else relative.parts
        return '.'.join(parts)

    def _reachable(self, sources, roots):
        names = {path: name for name, path in sources.items()}
        reachable = {names[path] for path in roots if path in names}
        pending = list(roots)
        seen = set()
        while pending:
            path = pending.pop()
            if path in seen or not path.exists():
                continue
            seen.add(path)
            for name in self._imported_names(path):
                parts = name.split('.')
                for length in range(len(parts), 0, -1):
                    candidate = '.'.join(parts[:length])
                    if candidate in sources and candidate not in reachable:
                        reachable.add(candidate)
                        pending.append(sources[candidate])
        return reachable

    def _imported_names(self, source):
        package = source.relative_to(APP).parts[:-1]
        names = []
        for node in ast.walk(ast.parse(source.read_text('utf-8'))):
            if isinstance(node, ast.Import):
                names.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    parent = node.module or ''
                else:
                    parent_parts = package[:len(package) - (node.level - 1)]
                    if node.module:
                        parent_parts = parent_parts + tuple(node.module.split('.'))
                    parent = '.'.join(parent_parts)
                if parent:
                    names.append(parent)
                for alias in node.names:
                    if alias.name != '*':
                        names.append(f'{parent}.{alias.name}' if parent else alias.name)
        return names
