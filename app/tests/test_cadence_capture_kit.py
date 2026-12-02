"""Offline tests for the Windows Capture verification kit."""
import ast
from contextlib import redirect_stdout
import gzip
from hashlib import sha256
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('cadence_capture_kit', ROOT / 'scripts/cadence_capture_kit.py')
kit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(kit)
from lcsc3d.eda.cadence_capture import validate_capture_xml


class CaptureKitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory(prefix='Capture kit ')
        cls.addClassCleanup(scratch.cleanup)
        cls.root = Path(scratch.name)
        cls.output = cls.root / 'kit'
        with patch.dict(os.environ), redirect_stdout(io.StringIO()):
            os.environ.pop('LOCALAPPDATA', None)
            kit.build(cls.output)
            if 'LOCALAPPDATA' in os.environ:
                raise AssertionError('kit.build leaked its temporary LOCALAPPDATA')
        cls.manifest = cls.output / 'manifest.json'
        cls.cases = json.loads(cls.manifest.read_text('utf-8'))['cases']

    def test_kit_files_are_lf_only_and_text_writes_pin_newline(self):
        for path in self.output.rglob('*'):
            if path.is_file():
                with self.subTest(file=path.relative_to(self.output).as_posix()):
                    self.assertNotIn(b'\r', path.read_bytes())
        # Text-mode writes on Windows would turn every LF into CRLF, so each one must pin newline.
        tree = ast.parse((ROOT / 'scripts/cadence_capture_kit.py').read_text('utf-8'))
        writes = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Attribute) and node.func.attr in ('write_text', 'open')]
        self.assertTrue(any(node.func.attr == 'write_text' for node in writes))
        for node in writes:
            if node.func.attr == 'open':
                mode = next((k.value.value for k in node.keywords if k.arg == 'mode'), None)
                if mode is None and node.args and isinstance(node.args[0], ast.Constant):
                    mode = node.args[0].value
                if not mode or not set(mode) & set('wax+'):
                    continue
            with self.subTest(line=node.lineno):
                newline = next((k.value for k in node.keywords if k.arg == 'newline'), None)
                self.assertIsInstance(newline, ast.Constant, node.lineno)
                self.assertEqual(newline.value, '\n')

    def test_build_writes_expected_cases_and_digests(self):
        names = {
            'C23922', 'C5209', 'C5423', 'C71035', 'C20916', 'C2040', 'C98976', 'C94598',
            'C2765186', 'C2765186_utf8', 'C456012', 'C163691', 'C8734', 'edge', 'all',
        }
        self.assertEqual(set(self.cases), names)
        self.assertTrue((self.output / 'CHECKLIST.md').is_file())
        tcl = (self.output / 'capture_import.tcl').read_text('utf-8')
        self.assertIn('[info script]', tcl)
        self.assertIn('cd $results', tcl)
        self.assertIn('file delete -- $olb', tcl)
        self.assertIn('set olb [file join $results', tcl)
        for token in ('apply ', '{*}', '-options', ' in {', ' ni {', 'dict ', 'lassign',
                      'try ', 'lmap', 'string cat', 'file tempfile', 'chan '):
            self.assertNotIn(token, tcl)
        self.assertEqual(set(tcl.splitlines()[-1].rsplit('{', 1)[1].rstrip('}').split()), names)
        self.assertEqual({f.name for f in (self.output / 'cases').iterdir()}, {f'{name}.xml' for name in names})
        for name, case in self.cases.items():
            with self.subTest(case=name):
                self.assertEqual(case['xml'], f'cases/{name}.xml')
                payload = (self.output / case['xml']).read_bytes()
                summaries = validate_capture_xml(payload)
                self.assertEqual(len(summaries), len(case['packages']))
                self.assertEqual(case['sha256'], sha256(payload).hexdigest())
                self.assertEqual(ET.fromstring(payload).find('Defn').get('name'), case['library'])
                self.assertEqual(case['ascii_safe'], name != 'C2765186_utf8')

        with gzip.open(kit.FIXTURES / 'official_ad_cases.json.gz', 'rt', encoding='utf-8') as stream:
            parts = {row['part'] for row in json.load(stream)['cases']}
        parts.update(path.stem for path in kit.FIXTURES.glob('C*.json') if path.stem[1:].isdigit())
        self.assertEqual(len(self.cases['all']['packages']), len(parts) + 1)
        bga, = self.cases['C20916']['packages']
        self.assertEqual((len(bga['units']), len(bga['pins'])), (3, 324))
        aliases, = [entry['detail']['aliases'] for entry in self.cases['C456012']['report']
                    if entry['code'] == 'capture_stacked_pins']
        self.assertEqual(aliases['7'], ['7_2', '7_3', '7_4'])
        connector = self.cases['C2765186_utf8']['packages'][0]['pins']
        self.assertEqual(connector, self.cases['C2765186']['packages'][0]['pins'])
        self.assertEqual([(p['number'], p['name'], p['type']) for p in connector if p['name'].startswith('EH')],
                         [('14', 'EH', 4), ('14_2', 'EH_2', 4), ('13', 'EH_3', 4), ('13_2', 'EH_4', 4)])

    def test_tcl_keeps_writes_in_results_and_tries_all_signatures(self):
        tclsh = shutil.which('tclsh')
        if tclsh is None:
            self.skipTest('tclsh is unavailable')
        harness = self.root / 'capture stub.tcl'
        harness.write_text(r'''
set runner [lindex $argv 0]
set resultDir [file join [file dirname $runner] results]
set originalDir [pwd]
proc checkPath {path} {
    if {[file dirname [file normalize $path]] ne $::resultDir || [pwd] ne $::resultDir} {
        error "unexpected path or working directory: $path [pwd]"
    }
}
proc XMATIC_XML2OLB {xml olb args} {
    checkPath $xml
    checkPath $olb
    if {[llength $args] > 0} {
        checkPath [lindex $args 1]
        checkPath [lindex $args 2]
    }
    set name [file rootname [file tail $olb]]
    switch -- $name {
        C5209 { set required 3 }
        C5423 { set required 0 }
        edge { error "mock library error\nsecond line" }
        default { set required 4 }
    }
    if {[llength $args] != $required} {
        error "mock wrong number of arguments"
    }
    set handle [open $olb w]
    puts $handle "mock OLB"
    close $handle
}
if {[lindex $argv 1] eq "with-export"} {
    proc XMATIC_OLB2XML {olb xml} {
        checkPath $olb
        checkPath $xml
        file copy -- [file rootname $olb].xml $xml
    }
}
source $runner
if {[pwd] ne $originalDir} { error "working directory changed" }
if {![catch {source $runner} message] || ![string match "results already exists*" $message]} {
    error "rerun would reuse existing results: $message"
}
''', 'utf-8')
        for mode in ('with-export', 'no-export'):
            with self.subTest(mode=mode):
                folder = self.root / mode
                shutil.copytree(self.output, folder)
                before = {file.relative_to(folder): file.read_bytes()
                          for file in folder.rglob('*') if file.is_file()}
                siblings = set(self.root.iterdir())
                run = subprocess.run([tclsh, str(harness), str(folder / 'capture_import.tcl'), mode],
                                     cwd=self.root, capture_output=True, text=True, timeout=15)
                self.assertEqual(run.returncode, 0, run.stderr)
                results = folder / 'results'
                self.assertEqual({file.relative_to(folder): file.read_bytes() for file in folder.rglob('*')
                                  if file.is_file() and results not in file.parents}, before)
                self.assertEqual(set(self.root.iterdir()), siblings)
                lines = (results / 'summary.txt').read_text('utf-8').splitlines()
                rows = {name: (status, error, exists, size)
                        for name, status, error, exists, size in (line.split('\t') for line in lines)}
                self.assertEqual(len(lines), len(self.cases))
                self.assertEqual(set(rows), set(self.cases))
                self.assertIn(r'mock library error\nsecond line', rows['edge'][1])
                self.assertEqual((rows['edge'][0], *rows['edge'][2:]), ('fail', '0', '0'))
                for name in set(self.cases) - {'edge'}:
                    self.assertEqual(rows[name][:3], ('ok', '', '1'), name)
                    self.assertEqual(int(rows[name][3]), (results / f'{name}.olb').stat().st_size)
                    self.assertEqual((results / f'{name}.export.xml').is_file(), mode == 'with-export')
                for name, argc in (('C23922', 6), ('C5209', 5), ('C5423', 2)):
                    log = (results / f'{name}.import.log').read_text('utf-8')
                    self.assertIn(f'{argc} arguments: ok', log)
                    self.assertIn('XMATIC_OLB2XML: ' + ('ok' if mode == 'with-export' else 'not available'), log)

    def _compare(self, case, path):
        output = io.StringIO()
        with redirect_stdout(output):
            status = kit.compare(self.manifest, case, path)
        return status, output.getvalue()

    def test_compare_matches_each_case_against_itself(self):
        for name, case in self.cases.items():
            with self.subTest(case=name):
                status, output = self._compare(name, self.output / case['xml'])
                self.assertEqual(status, 0, output)

    def test_compare_reports_a_changed_pin_type(self):
        original = self.output / self.cases['C23922']['xml']
        tree = ET.parse(original)
        first = tree.find('.//SymbolPinScalar/Defn')
        first.set('type', str((int(first.get('type')) + 1) % 8))
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            export = Path(temp) / 'tampered.xml'
            tree.write(export, encoding='utf-8')
            status, output = self._compare('C23922', export)
        self.assertEqual(status, 1)
        self.assertIn('1 differences', output)
        self.assertRegex(output, r'\| type\s+\|')

    def test_compare_reports_illegal_pin_rules_even_when_the_export_matches_the_manifest(self):
        tree = ET.parse(self.output / self.cases['edge']['xml'])
        units = tree.findall('Package/LibPart')
        second_unit = units[1].findall('NormalView/SymbolPinScalar/Defn')
        second_unit[0].set('name', 'p5_2')  # Non-power collision across units.
        second_unit[0].set('visible', '0')
        second_unit[1].set('name', 'p2')  # Collision with a Power pin.
        manifest = {'cases': {'edge': {'packages': kit.read_library(tree.getroot())}}}
        output = io.StringIO()
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            export = Path(temp) / 'tampered.xml'
            reference = Path(temp) / 'manifest.json'
            tree.write(export, encoding='utf-8')
            reference.write_text(json.dumps(manifest), encoding='utf-8')
            with redirect_stdout(output):
                status = kit.compare(reference, 'edge', export)
        self.assertEqual(status, 1)
        self.assertIn('3 differences', output.getvalue())
        self.assertRegex(output.getvalue(), r'/8\s+\| invisible non-power pin\s+\| visible\s+\| hidden')
        self.assertRegex(output.getvalue(), r'/8\s+\| duplicate non-power name\s+\| unique\s+\| p5_2')
        self.assertRegex(output.getvalue(), r'/9\s+\| duplicate non-power name\s+\| unique\s+\| p2')

    def test_compare_accepts_and_reports_translations_and_export_metadata(self):
        tree = ET.parse(self.output / self.cases['C23922']['xml'])
        root = tree.getroot()
        ET.SubElement(root, 'DefaultValues')
        ET.SubElement(root, 'Unexpected')
        package = root.find('Package/Defn')
        package.set('name', package.get('name').swapcase())
        for unit, (dx, dy) in zip(root.findall('Package/LibPart'), ((17, -23), (4, 6)), strict=True):
            definition = unit.find('Defn')
            definition.set('CellName', definition.get('CellName') + '_renamed')
            unit.find('NormalView/Defn').set('suffix', '.Other')
            for pin in unit.findall('NormalView/SymbolPinScalar/Defn'):
                pin.set('extra', 'ignored')
                for prefix in ('hotpt', 'start'):
                    for axis, delta in (('X', dx), ('Y', dy)):
                        key = prefix + axis
                        pin.set(key, str(int(pin.get(key)) + delta))
            physical = unit.find('PhysicalPart')
            physical[1:] = reversed(physical[1:])
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            export = Path(temp) / 'translated.xml'
            tree.write(export, encoding='utf-8')
            status, output = self._compare('C23922', export)
        self.assertEqual(status, 0, output)
        self.assertIn('uniform translation dx=17, dy=-23', output)
        self.assertIn('uniform translation dx=4, dy=6', output)
