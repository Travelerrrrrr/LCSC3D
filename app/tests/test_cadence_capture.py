"""Capture XML structure, coordinates and checked-in conversion results."""
from collections import Counter
from dataclasses import replace
from decimal import ROUND_HALF_UP
import gzip
from hashlib import sha1
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lcsc3d.core.app_logging import close_logging, configure_logging
from lcsc3d.core.errors import Cancelled, DownloadError, EdaError
from lcsc3d.eda.cadence_capture import (
    FORMAT, GRID, UnitPin, align_unit, build_capture_library, capture_pin_type,
    conversion_warnings, symbol_package, validate_capture_xml,
)
from lcsc3d.eda.cadence_common import CAPTURE_UNIT_MM, allegro_footprint_name
from lcsc3d.eda.eda_ir import D, Graphic, Pin, Point, Property, Stroke, SymbolUnit, dumps, loads
from lcsc3d.eda.easyeda_import import parse_component

FIXTURES = Path(__file__).parent / 'fixtures'
GOLDEN = FIXTURES / 'cadence_capture'


def fixture_cases():
    archive = json.loads(gzip.decompress((FIXTURES / 'official_ad_cases.json.gz').read_bytes()))
    archived = [(case['part'], case['data']) for case in archive['cases']]
    standalone = [(file.stem, json.loads(file.read_text('utf-8'))) for file in sorted(FIXTURES.glob('C*.json'))
                  if file.stem[1:].isdigit()]
    return archived, standalone


def pin_nodes(unit):
    pins = unit.findall('NormalView/SymbolPinScalar')
    numbers = unit.findall('PhysicalPart/PinNumber/Defn')
    return {n.get('number'): p for n, p in zip(numbers, pins, strict=True)}


def point(attrs, prefix):
    return int(attrs[prefix + 'X']), int(attrs[prefix + 'Y'])


def with_pin(component, pin_number='1', **changes):
    unit = component.symbol.units[0]
    index = next(i for i, item in enumerate(unit.items) if isinstance(item, Pin) and item.number == pin_number)
    items = list(unit.items)
    items[index] = replace(items[index], **changes)
    return replace(component, symbol=replace(component.symbol, units=(
        replace(unit, items=tuple(items)), *component.symbol.units[1:])))


class CaptureGridTests(unittest.TestCase):
    def test_shift_tie_and_outward_lengthening(self):
        pins = (UnitPin('1', (-5, -15), (5, -15)), UnitPin('2', (15, 5), (5, 5)))
        result = align_unit(pins)
        self.assertEqual(result.shift, (-5, -5))
        self.assertEqual(result.pins, (UnitPin('1', (-10, -20), (0, -20)), UnitPin('2', (10, 0), (0, 0))))
        self.assertEqual((result.lengthened, result.jogs, result.off_grid), ((), (), ()))
        pins = (UnitPin('1', (1, 0), (5, 0)), UnitPin('2', (11, 10), (5, 10)),
                *(UnitPin(str(y), (0, y), (5, y)) for y in (20, 30, 40)))
        result = align_unit(pins)
        self.assertEqual(result.shift, (0, 0))
        self.assertEqual(result.lengthened, (('1', 1), ('2', 9)))
        self.assertEqual(result.pins[:2], (UnitPin('1', (0, 0), (5, 0)), UnitPin('2', (20, 10), (5, 10))))

    def test_jog_checks_other_groups_and_preserves_order(self):
        pin = UnitPin('jog', (0, 5), (10, 5))
        fixed = (UnitPin('other', (0, 0), (-10, 0)), UnitPin('last', (0, 20), (10, 20)))
        result = align_unit((pin, *fixed))
        self.assertEqual(result.pins[0], UnitPin('jog', (0, 10), (10, 10)))
        self.assertEqual(result.jogs, (('jog', 5, (10, 10), (10, 5)),))
        blocked = align_unit((pin, UnitPin('first', (0, 0), (10, 0)), UnitPin('next', (0, 10), (10, 10))))
        self.assertEqual(blocked.pins[0], pin)
        self.assertEqual(blocked.off_grid, ('jog',))


class CaptureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archived, cls.standalone = fixture_cases()
        cls.components = {part: parse_component(data, part)
                          for part, data in sorted(dict(cls.archived + cls.standalone).items())}
        cls.edge = loads((FIXTURES / 'cadence_capture_edge.json').read_text('utf-8'))

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, LOCALAPPDATA=directory.name)
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(close_logging)
        self.log_dir = Path(directory.name) / 'LCSC3D' / 'logs'

    def golden(self, file, value):
        path = GOLDEN / file
        if os.environ.get('LCSC3D_UPDATE_GOLDEN') == '1':
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value)
        self.assertEqual(path.read_bytes(), value)

    def test_real_fixtures_grid_geometry_and_ir_immutability(self):
        components = list(self.components.values())
        snapshots = [dumps(component) for component in components]
        payload, errors, report = build_capture_library(components, 'AllFixtures')
        self.assertEqual(errors, {})
        self.assertEqual(len(components), 31)
        summary = validate_capture_xml(payload)
        self.assertEqual(len(summary), len(components))
        unit_total = sum(row['units'] for row in summary)
        # The 27 archived and 4 additional standalone symbols in this worktree have 39 units.
        self.assertEqual(unit_total, 39)
        self.assertTrue(all(row['off_grid_pins'] == 0 for row in summary))
        self.assertFalse(any(row['code'] == 'capture_pin_off_grid' for row in report))
        adjusted_units = set()
        totals = Counter()
        for row in report:
            if row['code'] in ('capture_pin_lengthened', 'capture_pin_jog'):
                detail = row['detail']
                adjusted_units.add((row['part'], detail['unit']))
                totals[row['part'], row['code']] += len(detail['pins'])
        self.assertEqual(unit_total - len(adjusted_units), 36)
        self.assertEqual(totals, {
            ('C94598', 'capture_pin_lengthened'): 1,
            ('C98976', 'capture_pin_lengthened'): 7,
            ('C98976', 'capture_pin_jog'): 2,
            ('C2040', 'capture_pin_jog'): 10,
        })
        for component, package in zip(components, ET.fromstring(payload).findall('Package'), strict=True):
            for source, unit in zip(component.symbol.units, package.findall('LibPart'), strict=True):
                nodes = pin_nodes(unit)
                points = [point(nodes[p.number][0].attrib, 'hotpt') for p in source.items if isinstance(p, Pin)]
                self.assertEqual(len(points), len(set(points)), component.part)
                self.assertTrue(all(x % GRID == y % GRID == 0 for x, y in points))
        self.assertEqual([dumps(component) for component in components], snapshots)

    def test_every_archive_and_standalone_variant_and_edge_passes_validation(self):
        # Some part numbers occur in both sources. Validate each variant independently.
        components = [parse_component(data, part) for part, data in self.archived + self.standalone]
        components.append(self.edge)
        payload, errors, _ = build_capture_library(components, 'AllFixtureVariants')
        self.assertEqual(errors, {})
        self.assertEqual(len(validate_capture_xml(payload)), len(components))

    def test_shift_only_geometry_matches_decimal_rounding_and_reported_shift(self):
        component = self.components['C23922']
        payload, errors, report = build_capture_library([component], 'ShiftOnly')
        self.assertFalse(errors)
        shifts = {entry['detail']['unit']: entry['detail']['shift_mil'] for entry in report
                  if entry['code'] == 'capture_grid_shift'}
        self.assertTrue(shifts)
        self.assertFalse({e['code'] for e in report} & {'capture_pin_lengthened', 'capture_pin_jog'})
        for source, unit in zip(component.symbol.units, ET.fromstring(payload).findall('Package/LibPart'), strict=True):
            shift = shifts.get(source.number, (0, 0))
            pins = pin_nodes(unit)
            for pin in (item for item in source.items if isinstance(item, Pin)):
                attrs = pins[pin.number][0].attrib
                for prefix, pos in (('hotpt', pin.connection), ('start', pin.body)):
                    converted = tuple(int((v / CAPTURE_UNIT_MM).to_integral_value(rounding=ROUND_HALF_UP)) + mil // 10
                                      for v, mil in zip((pos.x, -pos.y), shift))
                    self.assertEqual(point(attrs, prefix), converted, (source.number, pin.number))

    def test_payloads_are_lf_only_bytes(self):
        # Windows runners compare these bytes with LF goldens, so no platform line ending may leak in.
        licence = replace(self.edge.symbol, licence='first\r\nsecond\rthird\n')
        lines = replace(self.edge, symbol=licence)
        for components in ([*self.components.values(), self.edge], [lines]):
            for ascii_safe in (True, False):
                payload, errors, report = build_capture_library(components, 'LineEndings', ascii_safe=ascii_safe)
                self.assertFalse(errors)
                self.assertIsInstance(payload, bytes)
                self.assertNotIn(b'\r', payload)
                self.assertTrue(payload.startswith(b'<?xml version="1.0" encoding="UTF-8"?>\n<'))
                self.assertTrue(payload.endswith(b'>\n'))
                self.assertNotIn(b'\n\n', payload)
                self.assertNotIn('\r', json.dumps(report, ensure_ascii=False))
        props = ET.fromstring(build_capture_library([lines], 'LineEndings')[0]).findall(
            ".//SymbolUserProp/Defn[@name='Library Licence']")
        self.assertTrue(props)
        self.assertEqual({prop.get('val') for prop in props}, {'first\r\nsecond\rthird\n'})

    def test_golden_libraries_and_report(self):
        for component in [*(self.components[p] for p in ('C23922', 'C5209', 'C2040', 'C98976', 'C2765186', 'C163691')),
                          self.edge]:
            part = component.part
            with self.subTest(part=part):
                payload, errors, report = build_capture_library([component], part)
                self.assertFalse(errors)
                validate_capture_xml(payload)
                self.golden(part + '.xml', payload)
                self.golden(part + '.report.json', (json.dumps(report, indent=2, ensure_ascii=False) + '\n').encode())
        batch = [self.components[p] for p in ('C23922', 'C2040', 'C2765186')]
        payload, errors, report = build_capture_library(batch, 'LCSC3D')
        self.assertFalse(errors)
        self.assertEqual(build_capture_library(batch, 'LCSC3D'), (payload, errors, report))
        self.assertEqual(len(ET.fromstring(payload).findall('DefaultValues')), 1)
        self.assertEqual(len({row['name'].casefold() for row in validate_capture_xml(payload)}), 3)
        self.golden('library_multi.xml', payload)

    def test_edge_pins_graphics_properties_and_warnings(self):
        package, report = symbol_package(self.edge, 'Capture Edge')
        self.assertEqual(self.edge.schema_version, '1.5')
        self.assertEqual(package[0].get('pcbFootprint'), allegro_footprint_name(self.edge.footprint.name, self.edge.part))
        units = package.findall('LibPart')
        self.assertEqual([u[0].get('CellName') for u in units], ['Capture_EdgeA', 'Capture_EdgeB'])
        pins = dict(chain for unit in units for chain in pin_nodes(unit).items())
        self.assertEqual(list(pin_nodes(units[0])), ['1', '2', '3', '4', '5', '5_2', '5_3', '6', '7'])
        codes = [7, 7, 7, 7, 4, 4, 3, 6, 5, 4, 0, 2, 1, 4]
        self.assertEqual([int(pins[str(n)][0].get('type')) for n in range(1, 15)], codes)
        self.assertEqual([p[0].get('visible') for n, p in pins.items() if n != '2'], ['1'] * (len(pins) - 1))
        self.assertEqual(tuple(pins['2'][0].get(field) for field in ('name', 'type', 'visible')), ('P2', '7', '0'))
        self.assertEqual(pins['14'][0].get('name'), '14')
        self.assertEqual(pins['5'].find('IsDot/Defn').get('val'), '1')
        self.assertEqual(pins['6'].find('IsClock/Defn').get('val'), '1')
        self.assertEqual(pins['7'].find('IsNumberVisible/Defn').get('val'), '0')
        for offset, (alias, name) in enumerate((('5_2', 'P5_2'), ('5_3', 'P5_3')), 1):
            stacked = pins[alias]
            self.assertEqual(stacked[0].attrib, {**pins['5'][0].attrib, 'name': name,
                                                  'position': str(int(pins['5'][0].get('position')) + offset)})
            self.assertEqual([ET.tostring(f) for f in stacked[1:]], [ET.tostring(f) for f in pins['5'][1:]])
        view = units[0].find('NormalView')
        self.assertEqual(view.find('IsPinNamesVisible/Defn').get('val'), '1')
        self.assertEqual(view.find('Rect/Defn').get('lineStyle'), '1')
        self.assertEqual(view.find('Rect/Defn').get('fillStyle'), '1')
        self.assertEqual(view.find('Polygon/Defn').get('fillStyle'), '0')
        self.assertEqual(view.find('CommentText/TextFont/Defn').get('escapement'), '450')
        self.assertEqual(view.find('CommentText/TextFont/Defn').get('weight'), '700')
        self.assertEqual(point(view.find('CommentText/Defn').attrib, 'loc'), (3, -34))
        props = {p.get('name'): p.get('val') for p in view.findall('SymbolUserProp/Defn')}
        self.assertEqual(props, {'manufacturer': 'TI', 'Description': 'fixture', 'Source': self.edge.source,
                                 'Supplier Part': 'TEST-EDGE', 'Library Licence': 'Test licence'})
        actual = Counter(e['code'] for e in report)
        self.assertEqual(actual, {
            'capture_hidden_power_pin': 1, 'capture_power_out': 1, 'capture_pin_type_fallback': 2,
            'capture_quantized': 1, 'capture_rect_square_corners': 1, 'capture_stroke_width': 1,
            'capture_text_rotation': 1, 'capture_text_approx': 1, 'capture_pin_label_partial': 1,
            'capture_stacked_pins': 1, 'capture_property_skipped': 1, 'capture_property_ascii': 2, 'capture_pin_renamed': 1,
        })
        self.assertTrue(all(set(e) == {'part', 'domain', 'target', 'source_id', 'severity', 'code', 'message', 'detail'}
                            for e in report))
        self.assertEqual(next(e['detail']['max_error_mm'] for e in report if e['code'] == 'capture_quantized'), 0.1)
        hidden, = [e for e in report if e['code'] == 'capture_hidden_power_pin']
        self.assertEqual(hidden['severity'], 'warning')
        self.assertEqual(hidden['message'], '隐藏电源引脚在 Capture 中会按同名全局网络隐式连接')
        self.assertEqual(hidden['detail'], {'number': '2', 'name': 'P2', 'electrical': 'power'})
        self.assertEqual([e['detail']['original'] for e in report if e['code'] == 'capture_property_ascii'],
                         ['TI(德州仪器)', '测试 fixture'])
        warnings = conversion_warnings(report, self.edge.part)
        self.assertEqual(warnings, tuple(dict.fromkeys(e['message'] for e in report if e['severity'] == 'warning')))
        self.assertEqual(conversion_warnings(report, 'C0'), ())

    def test_policy_override_and_ascii_disabled(self):
        payload, errors, report = build_capture_library([self.edge], 'Edge', ascii_safe=False, electrical_policy='passive')
        self.assertFalse(errors)
        validate_capture_xml(payload)
        self.assertIn('TI(德州仪器)'.encode(), payload)
        self.assertEqual({(p.get('type'), p.get('visible'))
                          for p in ET.fromstring(payload).findall('.//SymbolPinScalar/Defn')}, {('4', '1')})
        self.assertFalse({e['code'] for e in report} & {
            'capture_hidden_power_pin', 'capture_power_out', 'capture_pin_type_fallback', 'capture_property_ascii',
            'capture_power_by_name',
        })
        shown, = [e for e in report if e['code'] == 'capture_hidden_pin_shown']
        self.assertEqual(shown['detail'], {'number': '2', 'name': 'P2', 'electrical': 'passive'})
        pin = Pin(name='VDD', electrical='bidirectional', visible=False)
        self.assertEqual(capture_pin_type(pin, 'passive'), (4, 'capture_hidden_pin_shown'))
        with self.assertRaisesRegex(DownloadError, '电气类型策略'):
            symbol_package(self.edge, 'Edge', electrical_policy='invalid')
        self.assertEqual(capture_pin_type(Pin(electrical='power_in', visible=False)), (7, 'capture_hidden_power_pin'))
        self.assertEqual(capture_pin_type(Pin(electrical='source_type_99')), (4, 'capture_pin_type_fallback'))

    def test_hidden_pin_types_and_warnings(self):
        for number, electrical, name, code, visible, codes in (
                ('1', 'input', 'GND', 0, '1', ('capture_hidden_pin_shown',)),
                ('1', 'source_type_99', 'P1', 4, '1', ('capture_pin_type_fallback', 'capture_hidden_pin_shown')),
                ('2', 'power_in', 'P2', 7, '0', ('capture_hidden_power_pin',)),
                ('1', 'power_out', 'P1', 7, '0', ('capture_hidden_power_pin', 'capture_power_out')),
                ('1', 'bidirectional', 'VBUS', 7, '0', ('capture_hidden_power_pin', 'capture_power_by_name')),
        ):
            with self.subTest(electrical=electrical):
                component = with_pin(self.edge, number, electrical=electrical, name=name, visible=False)
                payload, errors, report = build_capture_library([component], 'Visibility')
                self.assertEqual(errors, {})
                validate_capture_xml(payload)
                pin = pin_nodes(ET.fromstring(payload).find('Package/LibPart'))[number][0]
                self.assertEqual((pin.get('type'), pin.get('visible')), (str(code), visible))
                rows = [e for e in report if e['detail'].get('number') == number]
                self.assertEqual(tuple(e['code'] for e in rows), codes)
                self.assertEqual({e['severity'] for e in rows}, {'warning'})
                for row in rows:
                    self.assertEqual(row['detail']['electrical'], electrical)
                    if row['code'] in ('capture_hidden_pin_shown', 'capture_hidden_power_pin', 'capture_power_by_name'):
                        self.assertEqual(row['detail']['name'], name)
                self.assertEqual(capture_pin_type(Pin(name=name, electrical=electrical, visible=False)), (code, codes[0]))

    def test_repeated_power_names_keep_their_type_and_name(self):
        for part, expected in (
                ('C2040', {'IOVDD': ['49', '42', '33', '22', '10', '1'], 'DVDD': ['50', '23'], 'GND': ['57']}),
                ('C23922', {'VDD': ['1', '24', '48'], 'VSS': ['23', '47']}),
        ):
            with self.subTest(part=part):
                payload, errors, report = build_capture_library([self.components[part]], part)
                self.assertEqual(errors, {})
                validate_capture_xml(payload)
                pins = {number: node[0] for unit in ET.fromstring(payload).findall('Package/LibPart')
                        for number, node in pin_nodes(unit).items()}
                for name, numbers in expected.items():
                    self.assertEqual([n for n, pin in pins.items() if pin.get('name') == name], numbers)
                    self.assertEqual({pins[n].get('type') for n in numbers}, {'7'})
                self.assertFalse(any(e['code'] == 'capture_pin_renamed' for e in report))
                inferred = [e for e in report if e['code'] == 'capture_power_by_name']
                self.assertEqual({(e['detail']['number'], e['detail']['name'], e['detail']['electrical'])
                                  for e in inferred},
                                 {(n, name, 'bidirectional') for name, numbers in expected.items() for n in numbers}
                                 if part == 'C2040' else set())
                self.assertEqual(len(inferred), 9 if part == 'C2040' else 0)
                self.assertTrue(all(e['severity'] == 'warning' for e in inferred))

    def test_connector_stack_names_in_emission_order(self):
        for part, ascii_safe, power, mounts in (
                ('C2765186', True, {'GND': ('A1B12', 'B1A12'), 'VBUS': ('A4B9', 'B4A9')},
                 ['14', '14_2', '13', '13_2']),
                ('C2765186', False, {'GND': ('A1B12', 'B1A12'), 'VBUS': ('A4B9', 'B4A9')},
                 ['14', '14_2', '13', '13_2']),
                ('C456012', True, {'GND': ('A12', 'B12'), 'VBUS': ('A9', 'B9')}, ['7', '7_2', '7_3', '7_4']),
        ):
            with self.subTest(part=part, ascii_safe=ascii_safe):
                payload, errors, report = build_capture_library([self.components[part]], part, ascii_safe=ascii_safe)
                self.assertEqual(errors, {})
                validate_capture_xml(payload)
                pins = {n: node[0] for n, node in pin_nodes(ET.fromstring(payload).find('Package/LibPart')).items()}
                expected = list(zip(mounts, ('EH', 'EH_2', 'EH_3', 'EH_4'), strict=True))
                self.assertEqual([(n, pin.get('name')) for n, pin in pins.items() if pin.get('name').startswith('EH')],
                                 expected)
                self.assertEqual({pins[n].get('type') for n in mounts}, {'4'})
                for name, numbers in power.items():
                    self.assertEqual(tuple(n for n, pin in pins.items() if pin.get('name') == name), numbers)
                    self.assertEqual({pins[n].get('type') for n in numbers}, {'7'})
                renamed, = [e for e in report if e['code'] == 'capture_pin_renamed']
                self.assertEqual(renamed['severity'], 'warning')
                self.assertEqual(renamed['detail'], {'renamed': [dict(number=n, original='EH', name=name)
                                                                 for n, name in expected[1:]]})

    def test_names_are_allocated_across_units_and_power_aliases(self):
        first = with_pin(self.edge, name='G\x00ND', electrical='input')
        second_unit = first.symbol.units[1]
        second = replace(second_unit, items=(replace(second_unit.items[0], name='gnd', electrical='power'),
                                             *second_unit.items[1:]))
        component = replace(first, symbol=replace(first.symbol, units=(first.symbol.units[0], second)))
        payload, errors, report = build_capture_library([component], 'PackageNames',
                                                        pin_aliases={component.part: {'8': ('8_2',)}})
        self.assertEqual(errors, {})
        validate_capture_xml(payload)
        before, after = ET.fromstring(payload).findall('Package/LibPart')
        self.assertEqual(pin_nodes(before)['1'][0].get('name'), 'GND_2')
        pins = pin_nodes(after)
        self.assertEqual([(pins[n][0].get('name'), pins[n][0].get('type')) for n in ('8', '8_2')],
                         [('gnd', '7')] * 2)
        renamed, = [e for e in report if e['code'] == 'capture_pin_renamed']
        self.assertEqual(renamed['detail'], {'renamed': [dict(number='1', original='GND', name='GND_2')]})

    def test_names_links_alias_overrides_and_section_letters(self):
        base = self.components['C23922']
        long_name = 'M' * 23 + '_' + 'Z' * 16
        first = replace(base, symbol=replace(base.symbol, name=long_name))
        second = replace(first, part='C1', symbol=replace(first.symbol, name=long_name.lower()))
        payload, errors, _ = build_capture_library([first, replace(first, part='C1'), replace(first, part='C1')], 'Names')
        self.assertFalse(errors)
        names = [item['name'] for item in validate_capture_xml(payload)]
        self.assertEqual(names[0], long_name[:24] + '_' + sha1(long_name.encode()).hexdigest()[:6])
        self.assertEqual(len({name.casefold() for name in names}), 3)
        self.assertTrue(all(len(name) <= 31 for name in names))
        self.assertTrue(names[1].endswith('_C1') and names[2].endswith('_C1_2'))
        payload, errors, _ = build_capture_library(
            [replace(first, symbol=replace(first.symbol, name='__Foo中+__')),
             replace(second, symbol=replace(second.symbol, name='foo'))], 'Names')
        self.assertFalse(errors)
        self.assertEqual([row['name'] for row in validate_capture_xml(payload)], ['Foo', 'foo_C1'])

        aliases = {self.edge.part: {'5': ('custom',), 'missing': ('unused',)}}
        payload, errors, report = build_capture_library([self.edge], 'Overrides', pin_aliases=aliases,
                                                        footprint_names={self.edge.part: 'chosen_psm'})
        self.assertFalse(errors)
        package = ET.fromstring(payload).find('Package')
        self.assertEqual(package[0].get('pcbFootprint'), 'chosen_psm')
        self.assertIn('custom', pin_nodes(package.find('LibPart')))
        self.assertFalse(any(p.get('number') == 'unused' for p in package.findall('.//PinNumber/Defn')))
        unknown = next(e['detail']['aliases'] for e in report if e['code'] == 'capture_alias_without_pin')
        self.assertEqual(unknown, {'missing': ['unused']})
        payload, _, _ = build_capture_library([self.edge], 'Unlinked', footprint_names={self.edge.part: ''})
        self.assertEqual(ET.fromstring(payload).find('Package/Defn').get('pcbFootprint'), '')

        unit = self.edge.symbol.units[0]
        pin = unit.items[0]
        units = tuple(SymbolUnit(number=i, items=(replace(pin, number=str(i)),)) for i in range(1, 29))
        component = replace(self.edge, footprint=None, footprint_name='Test SOIC', symbol=replace(self.edge.symbol, units=units))
        package, _ = symbol_package(component, 'Sections')
        self.assertEqual(package[0].get('pcbFootprint'), 'test_soic')
        self.assertEqual([u[0].get('CellName') for u in package[-3:]], ['SectionsZ', 'SectionsAA', 'SectionsAB'])

    def test_properties_truncate_utf16_and_remove_xml_illegal_characters(self):
        long_value = 'x' * 32766 + '😀'
        symbol = replace(self.edge.symbol, properties=(
            Property('Detail', long_value), Property('Detail', 'duplicate'),
            Property('Controls', 'a\x00b\x01c\ufffed\t\ne'), Property('name', 'excluded'),
        ))
        component = replace(self.edge, title='\x00Å&B', symbol=symbol)
        payload, errors, report = build_capture_library([component], 'UTF-8', ascii_safe=False)
        self.assertFalse(errors)
        root = ET.fromstring(payload)
        props = {d.get('name'): d.get('val') for d in root.findall('Package/LibPart/NormalView/SymbolUserProp/Defn')}
        self.assertEqual(props['Detail'], 'x' * 32766)
        self.assertEqual(props['Controls'], 'abcd\t\ne')
        self.assertEqual(root.find('.//PartValue/Defn').get('name'), 'Å&B')
        self.assertNotIn('name', props)
        self.assertEqual(sum(e['code'] == 'capture_property_truncated' for e in report), 1)

    def test_library_licence_is_preserved_in_both_ascii_modes(self):
        component = self.components['C2765186']
        self.assertTrue(component.symbol.licence)
        self.assertFalse(component.symbol.licence.isascii())
        for ascii_safe in (True, False):
            with self.subTest(ascii_safe=ascii_safe):
                payload, errors, report = build_capture_library([component], 'Licence', ascii_safe=ascii_safe)
                self.assertFalse(errors)
                root = ET.fromstring(payload)
                prop, = root.findall(".//SymbolUserProp/Defn[@name='Library Licence']")
                self.assertEqual(prop.get('val'), component.symbol.licence)
                self.assertFalse(any(entry['detail'].get('name') == 'Library Licence' for entry in report))

    def test_library_licence_removes_illegal_characters_and_rejects_overflow(self):
        licence = '中' * 32762 + '\x00\uffff\r\n\t😀'
        symbol = replace(self.edge.symbol, licence=licence, properties=(Property('Library Licence', 'duplicate'),))
        component = replace(self.edge, symbol=symbol)
        payload, errors, report = build_capture_library([component], 'Licence')
        self.assertFalse(errors)
        props = ET.fromstring(payload).findall(".//SymbolUserProp/Defn[@name='Library Licence']")
        self.assertEqual([prop.get('val') for prop in props], [licence.replace('\x00\uffff', '')] * 2)
        self.assertFalse(any(entry['detail'].get('name') == 'Library Licence' for entry in report))

        oversized = replace(component, symbol=replace(symbol, licence=licence + 'x'))
        for ascii_safe in (True, False):
            with self.subTest(ascii_safe=ascii_safe), self.assertRaisesRegex(
                    DownloadError, '^Capture 属性值超出长度限制：Library Licence$'):
                symbol_package(oversized, 'Oversized', ascii_safe=ascii_safe)

        payload, errors, _ = build_capture_library([oversized], 'Oversized')
        self.assertIsNone(payload)
        self.assertEqual(errors, {(oversized.part, FORMAT): 'Capture 属性值超出长度限制：Library Licence'})

    def test_conversion_errors_and_partial_success_are_logged(self):
        diagonal = with_pin(self.edge, body=Point(D('1'), D('1')))
        duplicate = with_pin(self.edge, number='8')
        unit = self.edge.symbol.units[0]
        region = replace(unit, items=unit.items + (Graphic(kind='region', source_id='unsupported'),))
        unsupported = replace(self.edge, part='C90000002', symbol=replace(self.edge.symbol, units=(region,)))
        for component, message in ((diagonal, '非零的水平或垂直'), (duplicate, '编号为空或重复'),
                                   (with_pin(self.edge, number=''), '编号为空或重复')):
            with self.subTest(message=message), self.assertRaisesRegex(DownloadError, message):
                symbol_package(component, 'Broken')
        with self.assertRaises(EdaError) as error:
            symbol_package(unsupported, 'Unsupported')
        self.assertEqual(error.exception.eda_source_id, 'unsupported')

        configure_logging(directory=self.log_dir)
        payload, errors, report = build_capture_library([unsupported, self.edge], 'Mixed')
        self.assertEqual(set(errors), {(unsupported.part, FORMAT)})
        self.assertEqual(len(validate_capture_xml(payload)), 1)
        self.assertTrue(report)
        rows = [json.loads(line) for line in (self.log_dir / 'LCSC3D.log').read_text('utf-8').splitlines()]
        failure, = [row for row in rows if row['event'] == 'export.capture_conversion_failed']
        self.assertEqual((failure['part'], failure['format'], failure['stage']), (unsupported.part, FORMAT, 'convert'))
        self.assertEqual(failure['causes'][0]['eda_code'], 'unsupported_primitive')
        approximation, = [row for row in rows if row['event'] == 'export.approximation']
        self.assertEqual((approximation['part'], approximation['target']), (self.edge.part, 'capture'))
        self.assertTrue({'capture_hidden_power_pin', 'capture_pin_renamed'} <= set(approximation['warnings']))
        self.assertNotIn('TI(德州仪器)', json.dumps(rows, ensure_ascii=False))
        self.assertTrue(any(row['event'] == 'export.capture_library.started' and row['count'] == 2 for row in rows))
        self.assertIsNone(build_capture_library([unsupported], 'Failed')[0])

    def test_pin_rule_warnings_appear_in_logs_and_conversion_results(self):
        configure_logging(directory=self.log_dir)
        component = with_pin(self.edge, name='VBUS', electrical='bidirectional')
        component = with_pin(component, '7', visible=False)
        payload, errors, report = build_capture_library([component], 'PinRules')
        self.assertEqual(errors, {})
        validate_capture_xml(payload)
        warnings = conversion_warnings(report, component.part)
        self.assertIn('按引脚名识别为电源引脚', warnings)
        self.assertIn('重名的非电源引脚已加后缀', warnings)
        rows = [json.loads(line) for line in (self.log_dir / 'LCSC3D.log').read_text('utf-8').splitlines()]
        approximation, = [row for row in rows if row['event'] == 'export.approximation']
        self.assertTrue({'capture_power_by_name', 'capture_hidden_power_pin', 'capture_hidden_pin_shown', 'capture_pin_renamed'}
                        <= set(approximation['warnings']))

    def test_cancellation_propagates_from_an_item(self):
        calls = 0

        def check():
            nonlocal calls
            calls += 1
            if calls == 2:
                raise Cancelled()

        with self.assertRaises(Cancelled):
            build_capture_library([self.edge], 'Cancelled', check)
        self.assertEqual(calls, 2)

    def test_validator_rejects_invalid_xml(self):
        payload, _, _ = build_capture_library([self.edge], 'Validator')
        cases = (
            ('missing Defn', lambda r: r.find('.//Rect').remove(r.find('.//Rect/Defn'))),
            ('mismatched position', lambda r: r.find('.//PinNumber/Defn').set('position', '1')),
            ('non-integer coordinate', lambda r: r.find('.//SymbolBBox/Defn').set('x1', '-2.0')),
            ('bad type', lambda r: r.find('.//SymbolPinScalar/Defn').set('type', '9')),
            ('outside bbox', lambda r: r.find('.//PolygonPoint/Defn').set('x', '100000')),
            ('duplicate physical pin', lambda r: r.findall('.//PinNumber/Defn')[1].set('number', '1')),
            ('incorrect package kind', lambda r: r.find('.//Package/Defn').set('isHomogeneous', '1')),
            ('extra attribute', lambda r: r.find('.//Rect/Defn').set('extra', '0')),
        )
        for issue, tamper in cases:
            with self.subTest(issue=issue), self.assertRaises(DownloadError):
                root = ET.fromstring(payload)
                tamper(root)
                validate_capture_xml(ET.tostring(root))

    def test_validator_rejects_illegal_visibility_and_cross_unit_names(self):
        payload, _, _ = build_capture_library([self.edge], 'Validator')
        for field, value in (('visible', '0'), ('name', 'p5_2'), ('name', 'p2')):
            with self.subTest(field=field, value=value), self.assertRaisesRegex(
                    DownloadError, f'SymbolPinScalar {field}$'):
                root = ET.fromstring(payload)
                unit = root.findall('Package/LibPart')[1]
                pin_nodes(unit)['8'][0].set(field, value)
                validate_capture_xml(ET.tostring(root))

    def test_graphic_style_errors_and_path_contours(self):
        unit = self.edge.symbol.units[0]
        path = Graphic(kind='path', fill='#FFF', stroke=Stroke(style='dash_dot'),
                       path='M 0 0 L 2.54 0 L 2.54 2.54 Z M 0 0 L 0.01 0 L 5.08 0')
        items = (unit.items[0], path, Graphic(kind='ellipse', visible=False))
        component = replace(self.edge, symbol=replace(self.edge.symbol, units=(replace(unit, items=items),)))
        package, _ = symbol_package(component, 'Paths')
        view = package.find('LibPart/NormalView')
        self.assertEqual(len(view.findall('Polygon/PolygonPoint')), 3)
        self.assertEqual(view.find('Polygon/Defn').get('fillStyle'), '1')
        self.assertEqual(len(view.findall('Line')), 1)
        self.assertEqual(view.find('Line/Defn').get('lineStyle'), '3')
        self.assertIsNone(view.find('Ellipse'))
        bad = replace(path, stroke=Stroke(style='other'))
        component = replace(component, symbol=replace(component.symbol, units=(replace(unit, items=(items[0], bad)),)))
        with self.assertRaisesRegex(DownloadError, '符号线型'):
            symbol_package(component, 'Paths')
