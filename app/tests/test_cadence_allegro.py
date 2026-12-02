"""Offline fixture goldens and independent checks of replayed Allegro geometry."""

from collections import defaultdict
from dataclasses import replace
from functools import lru_cache
import gzip
import hashlib
from itertools import product
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cadence_replay import Interpreter, ReplayError, read, replay
from lcsc3d.core.app_logging import close_logging, get_log_directory
from lcsc3d.core.errors import Cancelled, DownloadError
from lcsc3d.eda import cadence_allegro as allegro
from lcsc3d.eda.cadence_common import allegro_footprint_name
from lcsc3d.eda.eda_geometry import path_points
from lcsc3d.eda.eda_ir import D, Graphic, Pad, Point, Via, dumps, loads
from lcsc3d.eda.easyeda_import import parse_component
from lcsc3d.models.model_export import resolve_models
from lcsc3d.models.model_geometry import ModelOrigin, euler_xyz


FIXTURES = Path(__file__).parent / 'fixtures'
CADENCE = FIXTURES / 'cadence_allegro'
PARTS = (
    'C2040', 'C20197', 'C2765186', 'C2753312', 'C2865092', 'C29073231',
    'C112537', 'C31966', 'C23922', 'C8734', 'C70373', 'C49118400',
    'C98976', 'C94598', 'C5879483', 'C57113', 'C5209', 'C165948', 'C456012',
)
STEP = (FIXTURES / 'model_offset_box.step').read_bytes()
STEP_HASH = hashlib.sha256(STEP).hexdigest()
# Changing this digest requires re-running the hardware test package.
RUNTIME_HASH = 'c19406ea465ad6174dc6ef29f9973ed0cc0340ac8b767110a472b247bf260d8b'
BODY = {'component_shape', 'top_component_shape', 'top_component_mark'}


@lru_cache(maxsize=1)
def source_cases():
    with gzip.open(FIXTURES / 'official_ad_cases.json.gz', 'rt', encoding='utf-8') as stream:
        cases = {case['part']: case['data'] for case in json.load(stream)['cases']}
    for part in PARTS:
        path = FIXTURES / (part + '.json')
        if part not in cases and path.exists():
            cases[part] = json.loads(path.read_text('utf-8'))
    data = json.loads((FIXTURES / 'model_origin_cases.json').read_text('utf-8'))
    for case in data['cases']:
        cases.setdefault(case['part'], case['component'])
    return cases


@lru_cache(maxsize=None)
def official(part):
    # Actual source placement, existing offline STEP, and a test-only origin
    # with no companion OBJ extent. No source-case dimensions become heights.
    component = parse_component(source_cases()[part], part)
    origin = ModelOrigin((0.25, -0.5, -0.125), 'c' * 64)
    return resolve_models(component, lambda ref: SimpleNamespace(
        data=STEP, identifier=ref.uuid, used_library=False), origin_fetch=lambda _: origin)


def hand(name):
    return loads((CADENCE / (name + '.json')).read_text('utf-8'))


def expected_pins(items):
    original = {i.number for i in items if isinstance(i, Pad) and not i.mechanical_hole and i.number}
    used = set()
    for item in items:
        if not isinstance(item, (Pad, Via)):
            continue
        if isinstance(item, Via) or item.mechanical_hole or not item.number:
            yield None, item
            continue
        number = item.number
        if number in used:
            suffix = 2
            while f'{number}_{suffix}' in original | used:
                suffix += 1
            number += f'_{suffix}'
        used.add(number)
        yield number, item


def coordinates(value):
    return float(value.x), float(value.y)


def package_points(points, center, angle):
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    ox, oy = coordinates(center)
    return [(ox + x*c - y*s, oy + x*s + y*c) for x, y in points]


def distance_to_edge(point, a, b):
    px, py = point
    ax, ay = a
    bx, by = b
    dx, dy = bx-ax, by-ay
    length_squared = dx*dx + dy*dy
    t = min(1, max(0, ((px-ax)*dx + (py-ay)*dy) / length_squared)) if length_squared else 0
    return math.hypot(px-ax-t*dx, py-ay-t*dy)


def distance_inside(point, polygon):
    edges = list(zip(polygon, polygon[1:] + polygon[:1]))
    px, py = point
    crossings = sum((ay > py) != (by > py) and px < ax + (bx-ax)*(py-ay)/(by-ay)
                    for (ax, ay), (bx, by) in edges)
    clearance = min(distance_to_edge(point, a, b) for a, b in edges)
    return clearance if crossings % 2 else -clearance


class CadenceTests(unittest.TestCase):
    def assertPoints(self, actual, expected, delta=1e-6):
        self.assertEqual(len(actual), len(expected))
        for point, wanted in zip(actual, expected):
            self.assertEqual(len(point), 2)
            for coord, value in zip(point, wanted):
                self.assertAlmostEqual(float(coord), float(value), delta=delta)

    def test_runtime_is_pinned_ascii_and_data_is_a_single_call(self):
        runtime = allegro.runtime_source()
        self.assertTrue(runtime.isascii())
        self.assertNotIn(b'\r', runtime)
        self.assertEqual(hashlib.sha256(runtime).hexdigest(), RUNTIME_HASH)
        for part in ('C2040', 'C20197'):
            component, assets = official(part)
            package = allegro.build_package(component, model_assets=assets)
            form, = read(package.data_il)
            self.assertEqual(form[0], 'lcsc3dBuildPackage')
            self.assertEqual(form[1][0], 'quote')
            self.assertEqual(form[1][1][:3], ['lcsc3d_package', 1, package.name])
            self.assertTrue(package.data_il.isascii())
            self.assertEqual(package.report['runtime_sha256'], RUNTIME_HASH)
            self.assertEqual(package.script_scr, (
                'skill load("lcsc3d_runtime.il")\n'
                f'skill load("{package.name}.il")\n'
                'exit\n').encode('ascii'))

    def test_outputs_are_lf_only_and_bytes(self):
        runtime_file = Path(allegro.__file__).with_name('cadence_runtime') / allegro.RUNTIME_FILE
        self.assertEqual(runtime_file.read_bytes(), allegro.runtime_source())
        component, assets = official('C2040')
        package = allegro.build_package(component, model_assets=assets)
        carriers = [package.data_il, allegro.report_json(package.report)]
        artifacts, report = allegro.build_library([component], model_assets=assets)
        for name, payload in artifacts.items():
            self.assertIsInstance(payload, bytes, name)
            if not name.endswith('.step'):
                carriers.append(payload)
        carriers.append(allegro.report_json(report))
        for payload in carriers:
            self.assertIsInstance(payload, bytes)
            self.assertNotIn(b'\r', payload)
        # A part number with line breaks must not leak a CR into the data file header.
        hostile = replace(component, part='C\r\n2040')
        self.assertNotIn(b'\r', allegro.build_package(hostile, model_assets=assets).data_il)

    @unittest.skipUnless(shutil.which('git') and (CADENCE.parents[3] / '.git').exists(), 'needs a Git checkout')
    def test_runtime_sha256_survives_a_crlf_checkout(self):
        root = CADENCE.parents[3]
        runtime = Path(allegro.__file__).with_name('cadence_runtime') / allegro.RUNTIME_FILE
        relative = runtime.relative_to(root).as_posix()

        def git(*arguments, cwd):
            subprocess.run(['git', *arguments], cwd=cwd, check=True, capture_output=True)

        with tempfile.TemporaryDirectory() as scratch:
            clone = Path(scratch)
            git('init', '-q', cwd=clone)
            shutil.copy2(root / '.gitattributes', clone / '.gitattributes')
            (clone / relative).parent.mkdir(parents=True)
            (clone / relative).write_bytes(runtime.read_bytes())
            git('add', '-A', cwd=clone)
            git('-c', 'user.name=t', '-c', 'user.email=t@example.com', 'commit', '-q', '-m', 'seed', cwd=clone)
            (clone / relative).unlink()
            git('-c', 'core.autocrlf=true', 'checkout', '-q', '--', '.', cwd=clone)
            self.assertEqual(hashlib.sha256((clone / relative).read_bytes()).hexdigest(), RUNTIME_HASH)

    def test_golden_packages(self):
        regenerate = os.environ.get('LCSC3D_REGEN_CADENCE_GOLDEN') == '1'
        seen = set()
        skipped = []
        for part in PARTS:
            if part not in source_cases():
                skipped.append(part)
                continue
            with self.subTest(part=part):
                component, assets = official(part)
                with patch.object(allegro, '_LOG'):
                    package = allegro.build_package(component, model_assets=assets)
                for ext, payload in (('.il', package.data_il), ('.json', allegro.report_json(package.report))):
                    path = CADENCE / 'golden' / (part + ext)
                    if regenerate:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(payload)
                    self.assertEqual(path.read_bytes(), payload, path.name)
                    seen.add(path.name)
                self.assert_replay(component, package)
        if regenerate:
            self.fail('Cadence goldens regenerated. Review the diff and rerun without LCSC3D_REGEN_CADENCE_GOLDEN.')
        self.assertEqual({path.name for path in (CADENCE / 'golden').iterdir()}, seen)
        if skipped:
            with self.subTest(missing=skipped):
                self.skipTest('Unavailable fixture parts: ' + ', '.join(skipped))

    def assert_replay(self, component, package):
        result = replay(allegro.runtime_source(), package.data_il)
        self.assertEqual(result.units, ['millimeters', 4])
        self.assertEqual(result.padstacks_on_disk, set(result.padstacks))
        self.assertTrue(result.saved and result.compiled)
        self.assertEqual(result.log_lines[-1], 'LCSC3D_OK complete ' + package.name)
        self.assertTrue(all(line.startswith('LCSC3D_OK ') for line in result.log_lines))
        for layer in ('REF DES/SILKSCREEN_TOP', 'REF DES/ASSEMBLY_TOP'):
            text, = [x for x in result.texts if x['layer'] == layer]
            self.assertEqual((text['text'], text['point']), ('REF*', [0, 0]))

        pins = list(expected_pins(component.footprint.items))
        self.assertEqual(len(result.pins), len(pins))
        expected_numbers = [number for number, _ in pins if number is not None]
        actual_numbers = [pin[0] for pin in result.pins if pin[0] is not None]
        self.assertEqual(len(actual_numbers), len(expected_numbers))
        self.assertEqual(set(actual_numbers), set(expected_numbers))
        pad_limits = []
        for (number, item), pin in zip(pins, result.pins):
            self.assertEqual(pin[0], number)
            self.assert_pad(item, pin, result, pad_limits)

        place, = result.shapes['PACKAGE GEOMETRY/PLACE_BOUND_TOP']
        self.assertTrue(place['filled'])
        lo, _, hi, _, closure = place['points']
        self.assertPoints(place['points'], [lo, (hi[0], lo[1]), hi, (lo[0], hi[1]), closure])
        self.assertEqual(lo, closure)
        for (xmin, ymin), (xmax, ymax) in pad_limits:
            self.assertLessEqual(float(lo[0]), xmin-0.25+1e-6)
            self.assertGreaterEqual(float(hi[0]), xmax+0.25-1e-6)
            self.assertLessEqual(float(lo[1]), ymin-0.25+1e-6)
            self.assertGreaterEqual(float(hi[1]), ymax+0.25-1e-6)
        for item in component.footprint.items:
            if isinstance(item, Graphic) and item.visible and item.layer in BODY and item.kind == 'region':
                for path in path_points(item.path, tolerance=0.00127):
                    for x, y in path:
                        self.assertLessEqual(float(lo[0]), x-0.25+1e-6)
                        self.assertLessEqual(float(lo[1]), y-0.25+1e-6)
                        self.assertGreaterEqual(float(hi[0]), x+0.25-1e-6)
                        self.assertGreaterEqual(float(hi[1]), y+0.25-1e-6)
        props = result.props.get(place['dbid'], {})
        self.assert_step_and_height(component, package, result, props)
        return result

    def assert_pad(self, item, pin, result, pad_limits):
        _, stack_name, x, y, rotation = pin
        self.assertRegex(stack_name, r'^[a-z0-9_-]{1,20}$')
        stack = result.padstacks[stack_name]
        drill, layers = stack['drill'], stack['layers']
        is_via = isinstance(item, Via)
        angle = 0 if is_via else item.rotation
        copper = item.center if is_via else item.copper_center
        origin = item.center if item.drill else copper
        custom = not is_via and item.shape == 'polygon'
        self.assertAlmostEqual(float(rotation), float(angle), delta=1e-6)
        if not custom or item.drill:
            self.assertPoints([(x, y)], [coordinates(origin)])
        if item.drill:
            self.assertEqual(drill['plating'],
                             'PLATED' if is_via or item.plated and not item.mechanical_hole else 'NON_PLATED')
            if not is_via and item.slot_length:
                axis = (item.rotation - item.drill_rotation) % 180
                dims = ((item.drill, item.slot_length) if abs(axis) == 90
                        else (item.slot_length, item.drill))
                self.assertEqual(drill['hole_type'], 'OVAL_SLOT')
                self.assertPoints([drill['slot_size']], [dims])
            else:
                self.assertEqual(drill['hole_type'], 'CIRCLE_DRILL')
                self.assertAlmostEqual(float(drill['diameter']), float(item.drill), delta=1e-6)
        else:
            self.assertIsNone(drill)
        if is_via:
            for side in ('TOP', 'DEFAULT_INTERNAL', 'BOTTOM', 'SOLDERMASK_TOP', 'SOLDERMASK_BOTTOM'):
                self.assertEqual(layers[side]['figure'], 'CIRCLE')
                self.assertPoints([layers[side]['size']], [(item.diameter, item.diameter)])
            radius = float(item.diameter / 2)
            cx, cy = coordinates(item.center)
            pad_limits.append(((cx-radius, cy-radius), (cx+radius, cy+radius)))
            return
        if item.mechanical_hole:
            self.assertIsNone(pin[0])
            self.assertEqual(set(layers), {'SOLDERMASK_TOP', 'SOLDERMASK_BOTTOM'})
            radius = float(item.drill / 2)
            cx, cy = coordinates(item.center)
            pad_limits.append(((cx-radius, cy-radius), (cx+radius, cy+radius)))
            return

        faces = ('TOP', 'BOTTOM') if item.drill else ('BOTTOM' if item.layer == 'bottom_copper' else 'TOP',)
        regular = ('TOP', 'DEFAULT_INTERNAL', 'BOTTOM') if item.drill else faces
        w, h = coordinates(item.size)
        if custom:
            polygon = list(map(coordinates, item.vertices))
            if polygon[0] == polygon[-1]:
                polygon.pop()
            if not item.drill and distance_inside(coordinates(copper), polygon) > 0.00127:
                self.assertPoints([(x, y)], [coordinates(copper)])
            clearance = distance_inside((float(x), float(y)), polygon)
            self.assertGreater(clearance, 0)
            diameter = min(w, h, 2*clearance)
            for side in regular:
                self.assertEqual(layers[side]['figure'], 'CIRCLE')
                self.assertPoints([layers[side]['size']], [(diameter, diameter)], delta=3e-6)
            for side in faces:
                def matches(shape):
                    pts = shape['points'][:-1]
                    return len(pts) == len(polygon) and all(
                        math.dist(tuple(map(float, actual)), expected) < 1e-6
                        for actual, expected in zip(pts, polygon))
                self.assertTrue(any(matches(shape) for shape in result.shapes['ETCH/' + side]), item.source_id)
            xs, ys = zip(*polygon)
            pad_limits.append(((min(xs), min(ys)), (max(xs), max(ys))))
            return

        figure = {'rect': 'SQUARE' if round(w, 6) == round(h, 6) else 'RECTANGLE',
                  'oval': 'OBLONG_X' if round(w, 6) >= round(h, 6) else 'OBLONG_Y',
                  'ellipse': 'CIRCLE'}[item.shape]
        for side in regular:
            self.assertEqual(layers[side]['figure'], figure)
            self.assertPoints([layers[side]['size']], [(w, h)])
            self.assertEqual(layers[side]['offset'], [0, 0])
        for side in faces:
            mask = 2 * float(item.solder_margin)
            if min(w+mask, h+mask) > 0:
                self.assertPoints([layers['SOLDERMASK_' + side]['size']], [(w+mask, h+mask)])
            if not item.drill:
                paste = 2 * float(item.paste_margin)
                if min(w+paste, h+paste) > 0:
                    self.assertPoints([layers['PASTEMASK_' + side]['size']], [(w+paste, h+paste)])
        if item.drill:
            self.assertFalse(any(layer.startswith('PASTEMASK') for layer in layers))
        expansion = max(0., 2*float(item.solder_margin))
        w, h = w+expansion, h+expansion
        if item.shape == 'rect':
            outline = list(product((-w/2, w/2), (-h/2, h/2)))
        else:
            radius = min(w, h)/2
            r = radius if item.shape == 'oval' else w/2
            outline = [(r*math.cos(a) + math.copysign((w-h)/2, math.cos(a)) if w > h else r*math.cos(a),
                        r*math.sin(a) + math.copysign((h-w)/2, math.sin(a)) if h > w else r*math.sin(a))
                       for a in (i*math.tau/128 for i in range(128))]
        center = origin if item.drill else copper
        outline = package_points(outline, center, angle)
        xs, ys = zip(*outline)
        pad_limits.append(((min(xs), min(ys)), (max(xs), max(ys))))

    def assert_step_and_height(self, component, package, result, props, *, sign=1):
        primary = component.models[0] if component.models else None
        asset = next((a for a in component.model_assets if primary and a.sha256 == primary.asset_id), None)
        if asset is None:
            self.assertIsNone(result.step_call)
            self.assertEqual(package.step_files, ())
        else:
            self.assertEqual(result.step_call[:3], ('primary', None, asset.sha256 + '.step'))
            self.assertEqual(package.step_files, (('step/' + asset.sha256 + '.step', STEP),))
            transform = primary.transform
            rx, ry, rz = euler_xyz([transform[i:i+3] for i in (0, 4, 8)])
            for key, value in zip(('offset_x', 'offset_y', 'offset_z', 'rotation_x', 'rotation_y', 'rotation_z'),
                                  (transform[3], transform[7], transform[11], rx, ry, sign*rz)):
                self.assertAlmostEqual(float(result.step_mapping[key]), float(value), delta=1e-6)
        if asset and asset.reference_extent:
            corners = tuple(product(*zip(asset.reference_extent[:3], asset.reference_extent[3:])))
            transformed = [
                [sum(t*v for t, v in zip(transform[i:i+3], corner)) + transform[i+3] for i in (0, 4, 8)]
                for corner in corners
            ]
            xs, ys, heights = zip(*transformed)
            place, = result.shapes['PACKAGE GEOMETRY/PLACE_BOUND_TOP']
            lo, _, hi, *_ = place['points']
            self.assertLessEqual(lo[0], min(xs) - D('.25'))
            self.assertLessEqual(lo[1], min(ys) - D('.25'))
            self.assertGreaterEqual(hi[0], max(xs) + D('.25'))
            self.assertGreaterEqual(hi[1], max(ys) + D('.25'))
            self.assertAlmostEqual(float(props['PACKAGE_HEIGHT_MAX']), float(max(heights)), delta=1e-6)
            if min(heights) > 0:
                self.assertAlmostEqual(float(props['PACKAGE_HEIGHT_MIN']), float(min(heights)), delta=1e-6)
            else:
                self.assertNotIn('PACKAGE_HEIGHT_MIN', props)
            self.assertEqual(package.report['packages'][0]['height']['source'], 'reference_extent')
        else:
            self.assertEqual(props, {})
            entries = [e for e in package.report['entries'] if e['code'] == 'package_height_unknown']
            self.assertEqual([e['reason'] for e in entries], ['no_model' if primary is None else 'no_reference_extent'])

    def test_duplicate_pin_numbers(self):
        expected = {'C2765186': [('13', '13_2'), ('14', '14_2')],
                    'C456012': [('7', f'7_{i}') for i in (2, 3, 4)],
                    'C70373': [('1', f'1_{i}') for i in (2, 3, 4)]}
        for part, renames in expected.items():
            with self.subTest(part=part), self.assertLogs(allegro.__name__, 'WARNING') as logs:
                component, assets = official(part)
                package = allegro.build_package(component, model_assets=assets)
                policy = package.report['policies']['duplicate_pad_numbers']
                self.assertEqual(policy, 'rename_suffix')
                entries = [e for e in package.report['entries'] if e['code'] == 'allegro_duplicate_pad_renamed']
                self.assertCountEqual([(e['original'], e['assigned']) for e in entries], renames)
                self.assertTrue(all(e['part'] == part and e['source_id'] and e['severity'] == 'warning' for e in entries))
                messages = allegro.conversion_warnings(component)
                self.assertEqual([e['message'] for e in entries], list(messages))
                self.assertEqual(len(logs.records), len(renames))
                self.assertTrue(all(message in row.getMessage() for message, row in zip(messages, logs.records)))

        component = hand('custom_pads')
        pad = component.footprint.items[0]
        npth = replace(component.footprint.items[-1], number='1', plated=False)
        hole_center = Point(D(10), D(5))
        hole = replace(npth, number='1_3', mechanical_hole=True, center=hole_center, copper_center=hole_center)
        via = Via(center=Point(D(20), D(20)), diameter=D('1'), drill=D('.5'))
        footprint = replace(component.footprint, items=(pad, via, npth, replace(pad, number='1_2'),
                                                        hole, replace(pad, number='')))
        self.assertEqual(allegro.allegro_pin_numbers(footprint),
                         (('1', '1'), ('1', '1_3'), ('1_2', '1_2'), ('1_3', ''), ('', '')))
        with self.assertLogs(allegro.__name__, 'WARNING'):
            package = allegro.build_package(replace(component, footprint=footprint))
        result = replay(allegro.runtime_source(), package.data_il)
        numbers = ['1', None, '1_3', '1_2', None, None]
        self.assertEqual([number for number, _ in expected_pins(footprint.items)], numbers)
        self.assertEqual([pin[0] for pin in result.pins], numbers)
        self.assertEqual(result.padstacks[result.pins[2][1]]['drill']['plating'], 'NON_PLATED')

    def test_custom_pads_and_offsets(self):
        component = hand('custom_pads')
        package = allegro.build_package(component)
        result = replay(allegro.runtime_source(), package.data_il)
        octagon, ellipse, offset, swapped = result.pins
        for pin in (octagon, ellipse):
            self.assertEqual(result.padstacks[pin[1]]['layers']['TOP']['figure'], 'CIRCLE')
        oct_shape, ellipse_shape = result.shapes['ETCH/TOP']
        self.assertPoints(oct_shape['points'], [
            (-1.5, -1), (1.5, -1), (2, -.5), (2, .5),
            (1.5, 1), (-1.5, 1), (-2, .5), (-2, -.5), (-1.5, -1)])
        self.assertGreater(len(ellipse_shape['points']), 16)
        for x, y in ellipse_shape['points']:
            self.assertAlmostEqual(((float(x)-5)/2)**2 + float(y)**2, 1, delta=3e-6)
        offset_stack = result.padstacks[offset[1]]
        self.assertEqual(offset[2:], (0, 5, 30))
        self.assertPoints([offset_stack['layers']['TOP']['offset']],
                          [(.2*math.cos(math.pi/6), -.2*math.sin(math.pi/6))])
        self.assertEqual(result.padstacks[swapped[1]]['drill']['slot_size'], [D('.8'), D('1.6')])
        warnings = defaultdict(list)
        for entry in package.report['entries']:
            warnings[entry['code']].append(entry['source_id'])
        self.assertEqual(warnings['cadence_custom_pad_degraded'], ['octagon', 'ellipse'])
        self.assertEqual(warnings['allegro_pad_offset'], ['offset'])
        mask, = [s for s in result.shapes['PACKAGE GEOMETRY/SOLDERMASK_TOP']
                 if min(pt[0] for pt in s['points']) < 0]
        self.assertEqual(min(row[0] for row in mask['points']), D('-2.1'))
        paste, = result.shapes['PACKAGE GEOMETRY/PASTEMASK_TOP']
        self.assertEqual(min(row[0] for row in paste['points']), D('-1.95'))

    def test_unsupported_pad_geometry_fails_closed(self):
        component = hand('invalid_pads')
        for pad, message in zip(component.footprint.items, ('相对角度', '顶层、底层或全铜层')):
            with self.subTest(pad=pad.source_id), self.assertRaisesRegex(DownloadError, message):
                allegro.build_package(replace(component, footprint=replace(component.footprint, items=(pad,))))
        pad = hand('custom_pads').footprint.items[-1]
        for change, message in (({'layer': 'top_copper'}, '单面'), ({'drill': D(0), 'slot_length': D(0)}, '无孔'),
                                ({'slot_length': D('.1')}, '槽孔长度')):
            with self.subTest(change=change), self.assertRaisesRegex(DownloadError, message):
                footprint = replace(component.footprint, items=(replace(pad, **change),))
                allegro.build_package(replace(component, footprint=footprint))

    def test_model_rotation_extent_and_options(self):
        component = hand('model_pose')
        self.assertEqual(dumps(loads(dumps(component))), dumps(component))
        previous = None
        for sign in (1, -1):
            with self.subTest(sign=sign):
                package = allegro.build_package(
                    component, options=allegro.AllegroOptions(step_rz_sign=sign), model_assets={STEP_HASH: STEP})
                result = replay(allegro.runtime_source(), package.data_il)
                bound, = result.shapes['PACKAGE GEOMETRY/PLACE_BOUND_TOP']
                self.assert_step_and_height(component, package, result, result.props[bound['dbid']], sign=sign)
                self.assertEqual(package.report['policies']['step_rz_sign'], sign)
                self.assertTrue(package.report['policies']['step_pending_hardware_verification'])
                self.assertTrue(all(result.step_mapping['rotation_' + axis] for axis in 'xyz'))
                if previous is not None:
                    flipped = dict(previous, rotation_z=-previous['rotation_z'])
                    self.assertEqual(result.step_mapping, flipped)
                previous = result.step_mapping
        package = allegro.build_package(component, options=allegro.AllegroOptions(attach_step=False))
        self.assertIn(b'(step nil)', package.data_il)
        self.assertEqual(package.step_files, ())
        result = replay(allegro.runtime_source(), package.data_il)
        self.assertIsNone(result.step_call)
        self.assertTrue(result.props)
        for bad_sign in (0, 2, True, '1'):
            with self.assertRaises(DownloadError):
                allegro.AllegroOptions(step_rz_sign=bad_sign)
        for attach_step in (True, False):
            with self.assertRaisesRegex(DownloadError, '不支持缩放'):
                allegro.build_package(hand('model_scaled'), model_assets={STEP_HASH: STEP},
                                      options=allegro.AllegroOptions(attach_step=attach_step))
        for assets in (None, {STEP_HASH: b'wrong'}):
            with self.assertRaisesRegex(DownloadError, '资源缺失或校验不一致'):
                allegro.build_package(component, model_assets=assets)

    def test_height_unknown_for_degenerate_reference_and_additional_models(self):
        component = hand('model_pose')
        asset, = component.model_assets
        primary, = component.models
        point_asset = replace(asset, reference_extent=(D(0),)*6)
        component = replace(component, model_assets=(point_asset,),
                            models=(primary, replace(primary, source_id='secondary')))
        package = allegro.build_package(component, model_assets={STEP_HASH: STEP})
        self.assertEqual(package.report['packages'][0]['height'], {'reason': 'invalid_extent'})
        self.assertEqual([e['code'] for e in package.report['entries']],
                         ['allegro_extra_model_skipped', 'package_height_unknown'])
        self.assertFalse(replay(allegro.runtime_source(), package.data_il).props)

    def test_replayer_whitelist_and_errset(self):
        runner = Interpreter()
        self.assertEqual(runner.run(b'(errset nil)'), [None])
        self.assertIsNone(runner.run(b'(errset (error "expected"))'))
        self.assertIsNone(runner.run(b'(errset (quotient 1 0))'))
        self.assertEqual(runner.run(b'(let ((n 3)) (plus n 2))'), 5)
        self.assertEqual(runner.run(b'(let ((n 3)) (procedure (readN) n)) (let ((n 4)) (readN))'), 3)
        self.assertEqual(runner.run(br'(list "a\"b" "c\\d" "e\nf" "(")'), ['a"b', 'c\\d', 'e\nf', '('])
        for source in (b'(bad 1)', b'(errset (bad 1))', b'list(1)', b'(list 1:2)',
                       b'(list foo->bar)', b'(list 1 + 2)', b'(getq ref name)'):
            with self.subTest(source=source), self.assertRaises(ReplayError):
                runner.run(source)

    def test_runtime_failure_logs(self):
        component = hand('model_pose')
        package = allegro.build_package(component, model_assets={STEP_HASH: STEP})
        result = replay(allegro.runtime_source(), package.data_il, fail_step=True, fail_compile=True)
        self.assertIsNone(result.step_mapping)
        self.assertTrue(result.saved)
        self.assertFalse(result.compiled)
        self.assertIn('LCSC3D_WARN step_map_failed ' + package.name, result.log_lines)
        self.assertIn('LCSC3D_WARN compile_failed ' + package.name, result.log_lines)
        for marker in (b'2', b'1.0'):
            runner = Interpreter()
            runner.run(allegro.runtime_source())
            bad = package.data_il.replace(b'lcsc3d_package 1', b'lcsc3d_package ' + marker, 1)
            with self.assertRaisesRegex(ReplayError, 'unsupported_format'):
                runner.run(bad)
            self.assertEqual(runner.result.calls, [])
            self.assertEqual(runner.result.log_lines, ['LCSC3D_ERR unsupported_format ' + package.name])
        runner = Interpreter()
        runner.run(allegro.runtime_source())
        bad = package.data_il.replace(b'  (padstacks\n', b'  (padstacksX\n', 1)
        with self.assertRaisesRegex(ReplayError, 'missing_section'):
            runner.run(bad)
        self.assertEqual(runner.result.calls, [])
        self.assertFalse(runner.result.saved)
        missing_stack = package.data_il.replace(b'(pins\n    ("1" "', b'(pins\n    ("1" "missing_', 1)
        runner = Interpreter()
        runner.run(allegro.runtime_source())
        with self.assertRaisesRegex(ReplayError, 'pin_failed'):
            runner.run(missing_stack)
        self.assertFalse(runner.result.saved)
        self.assertTrue(runner.result.log_lines[-1].startswith('LCSC3D_ERR pin_failed '))

    def test_package_names_match_shared_rule(self):
        component = hand('custom_pads')
        name = 'NFBGA-324_L15.0-W15.0-R18-C18-P0.80-BL'
        for source in (name, name.replace('.', '_'), '', '中文', 'sot23'):
            with self.subTest(name=source):
                named = replace(component, footprint=replace(component.footprint, name=source))
                package = allegro.build_package(named)
                expected = allegro_footprint_name(source, named.part)
                self.assertEqual(package.name, expected)
                self.assertEqual(package.report['packages'][0]['package'], expected)
                self.assertRegex(package.name, r'^[a-z0-9_-]{1,31}$')

    def test_reserved_package_names_fail_closed(self):
        component = hand('custom_pads')
        reserved = ('lcsc3d_runtime', 'con', 'prn', 'aux', 'nul',
                    *(f'{prefix}{i}' for prefix in ('com', 'lpt') for i in range(1, 10)))
        for name in reserved:
            with self.subTest(name=name):
                named = replace(component, footprint=replace(component.footprint, name=f'__{name.upper()}__'))
                with self.assertRaisesRegex(DownloadError, f'{name}.*保留名称'):
                    allegro.build_package(named)
                with self.assertRaisesRegex(DownloadError, f'{name}.*保留名称'):
                    allegro.build_library([component, named])
        fallback = replace(component, part='CON', footprint=replace(component.footprint, name=''))
        with self.assertRaisesRegex(DownloadError, 'con.*保留名称'):
            allegro.build_package(fallback)

    def test_library_dedup_and_determinism(self):
        c1, assets = official('C23922')
        c2, assets2 = official('C8734')
        assets = {**assets, **assets2}
        snapshots = [dumps(c) for c in (c1, c2)]
        first = allegro.build_package(c1, model_assets=assets)
        self.assertEqual(first, allegro.build_package(c1, model_assets=assets))
        artifacts, report = allegro.build_library([c2, c1], model_assets=assets)
        self.assertEqual((artifacts, report), allegro.build_library([c1, c2], model_assets=assets))
        self.assertEqual(set(artifacts), {
            'allegro/lcsc3d_runtime.il', f'allegro/{first.name}.il', f'allegro/{first.name}.scr',
            'step/' + STEP_HASH + '.step'})
        self.assertEqual(artifacts['allegro/lcsc3d_runtime.il'], allegro.runtime_source())
        self.assertEqual(artifacts[f'allegro/{first.name}.il'], first.data_il)
        self.assertEqual([p['package'] for p in report['packages']], [first.name]*2)
        self.assertEqual([dumps(c) for c in (c1, c2)], snapshots)
        model = c2.models[0]
        shifted = replace(model, transform=model.transform[:3] + (D(50),) + model.transform[4:])
        reused, shared_report = allegro.build_library([c1, replace(c2, models=(shifted,))], model_assets=assets)
        self.assertEqual(reused, artifacts)
        self.assertIn('allegro_shared_package_model_differs', [e['code'] for e in shared_report['entries']])

        index, copper = next((i, item) for i, item in enumerate(c2.footprint.items) if isinstance(item, Pad))
        changed = replace(copper, copper_center=Point(D(42), D(0)))
        items = c2.footprint.items
        c2 = replace(c2, footprint=replace(c2.footprint, name=f'__{c2.footprint.name}__',
                                            items=items[:index] + (changed,) + items[index+1:]))
        self.assertNotEqual(c1.footprint.name, c2.footprint.name)
        self.assertEqual(allegro_footprint_name(c2.footprint.name, c2.part), first.name)
        other = first.name[:29] + '_2'
        artifacts, report = allegro.build_library([c1, c2], model_assets=assets)
        self.assertEqual((artifacts, report), allegro.build_library([c2, c1], model_assets=assets))
        self.assertEqual([(p['part'], p['package']) for p in report['packages']],
                         [(c1.part, first.name), (c2.part, other)])
        entry, = [e for e in report['entries'] if e['code'] == 'allegro_package_name_suffixed']
        self.assertEqual((entry['part'], entry['original'], entry['package'], entry['severity']),
                         (c2.part, first.name, other, 'warning'))
        form, = read(artifacts[f'allegro/{other}.il'])
        self.assertEqual(form[1][1][2], other)
        self.assertIn(f'skill load("{other}.il")'.encode('ascii'), artifacts[f'allegro/{other}.scr'])

    def test_graphics_bounds_and_ascii(self):
        component = hand('custom_pads')
        polygon = 'M 40 40 L 41 40 L 41 41 L 40 41 Z'
        remote = (Point(D(100), D(100)), Point(D(101), D(102)))
        graphics = (
            Graphic('region', path=polygon, layer='outline', source_id='outline'),
            Graphic('region', path=polygon, layer='all_copper', region_type='npth', source_id='npth'),
            Graphic('region', path=polygon, layer='top_paste'),
            Graphic('region', path=polygon, layer='bottom_copper'),
            Graphic('region', path=polygon, layer='top_assembly', region_type='cutout'),
            Graphic('polyline', remote, layer='bottom_silk'),
            Graphic('polyline', remote, layer='documentation', source_id='docs'),
            Graphic('text', remote[:1], layer='bottom_silk', text='a"b\\c\nd',
                    justify='end', mirrored=True, rotation=D(45), source_id='label'),
        )
        component = replace(component, footprint=replace(
            component.footprint, items=component.footprint.items + graphics))
        package = allegro.build_package(component)
        result = replay(allegro.runtime_source(), package.data_il)
        self.assertEqual(len(result.shapes['ROUTE KEEPOUT/ALL']), 2)
        self.assertTrue(result.shapes['PACKAGE GEOMETRY/PASTEMASK_TOP'])
        self.assertTrue(result.shapes['ETCH/BOTTOM'])
        self.assertFalse(result.shapes['PACKAGE GEOMETRY/ASSEMBLY_TOP'])
        self.assertIn('PACKAGE GEOMETRY/ASSEMBLY_TOP', [p['layer'] for p in result.paths])
        self.assertIn('PACKAGE GEOMETRY/SILKSCREEN_BOTTOM', [p['layer'] for p in result.paths])
        place, = result.shapes['PACKAGE GEOMETRY/PLACE_BOUND_TOP']
        self.assertLess(max(x for x, _ in place['points']), 40)
        self.assertGreater(result.extents[1][0], 100)
        text, = [t for t in result.texts if t['layer'].endswith('SILKSCREEN_BOTTOM')]
        self.assertEqual(text['text'], graphics[-1].text)
        self.assertEqual(text['point'], [100, 100])
        self.assertEqual(text['orientation']['justify'], 'right')
        self.assertTrue(text['orientation']['mirrored'])
        self.assertEqual(text['orientation']['rotation'], 45)
        entries = {e['code']: e['source_id'] for e in package.report['entries']}
        self.assertEqual([e['source_id'] for e in package.report['entries']
                          if e['code'] == 'allegro_outline_keepout'], ['outline', 'npth'])
        self.assertEqual(entries['allegro_documentation_skipped'], 'docs')
        self.assertEqual(entries['cadence_text_font_lost'], 'label')
        non_ascii = replace(graphics[-1], text='文字')
        with self.assertRaisesRegex(DownloadError, 'ASCII'):
            allegro.build_package(replace(component, footprint=replace(
                component.footprint, items=component.footprint.items[:-1] + (non_ascii,))))

    def test_cancellation_and_structured_logging(self):
        component = hand('custom_pads')
        calls = 0

        def check():
            nonlocal calls
            calls += 1
            if calls == 8:
                raise Cancelled()

        close_logging()
        with tempfile.TemporaryDirectory() as profile, patch.dict(os.environ, LOCALAPPDATA=profile):
            try:
                with self.assertRaises(Cancelled):
                    allegro.build_package(component, check=check)
                with self.assertRaises(DownloadError):
                    allegro.build_package(hand('invalid_pads'))
                allegro.build_package(component)
                rows = [json.loads(line) for line in (get_log_directory() / 'LCSC3D.log').read_text('utf-8').splitlines()]
                by_event = {row['event']: row for row in rows}
                prefix = 'export.cadence_allegro_package'
                self.assertIn(prefix + '.cancelled', by_event)
                error = by_event[prefix + '.failed']
                self.assertEqual(error['error'], 'DownloadError')
                self.assertTrue(error['error_id'])
                self.assertIn(prefix + '.finished', by_event)
                self.assertEqual(by_event['export.cadence_allegro_warning']['code'], 'package_height_unknown')
            finally:
                close_logging()


if __name__ == '__main__':
    unittest.main()
