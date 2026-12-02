"""Capture Library XML target (Beta), minimum Capture 17.2.

LCSC3D never runs Cadence. Capture coordinates are integer 10-mil units, Y down,
converted from Decimal millimetres, Y up. Align each unit to a 100-mil grid by
shifting it first, then extending pins outward, then adding perpendicular jogs.
"""
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha1
from itertools import groupby, pairwise
import re
from xml.etree import ElementTree as ET

from lcsc3d.core.app_logging import log_event, record_error, safe_part, traced
from lcsc3d.core.errors import DownloadError
from lcsc3d.eda import cadence_common
from lcsc3d.eda.cadence_capture_grid import GRID, PIN_GEOMETRY_ERROR, UnitPin, align_unit
from lcsc3d.eda.cadence_common import CAPTURE_UNIT_MM, allegro_footprint_name, pad_number_aliases
from lcsc3d.eda.eda_ir import Pin, decimal, graphic_paths
from lcsc3d.eda.eda_targets import KICAD, TargetCapabilities
from lcsc3d.eda.kicad import ELECTRICAL_POLICIES

CAPTURE_STATUS = 'beta'
MIN_CAPTURE_VERSION = '17.2'
FORMAT = 'CADENCE_CAPTURE'
FORMAT_LABEL = 'Cadence Capture 符号库 (Beta)'
CAPTURE = TargetCapabilities('Capture 17.2+ (Beta)', ('Library XML (Capture 17.2)',),
                             KICAD.features, frozenset({'rect', 'ellipse', 'polyline', 'polygon', 'path', 'text'}),
                             frozenset(), frozenset())

_PIN_TYPES = {'unspecified': 4, 'input': 0, 'bidirectional': 1, 'output': 2, 'open_collector': 3,
              'passive': 4, 'tri_state': 5, 'open_emitter': 6, 'power': 7, 'power_in': 7, 'power_out': 7}
_LINE_STYLES = {'solid': 0, 'dash': 1, 'dot': 2, 'dash_dot': 3}
_SCHEMA = '{http://www.w3.org/2001/XMLSchema-instance}noNamespaceSchemaLocation'
_FIELDS = ('1ST', '2ND', '3RD', '4TH', '5TH', '6TH', '7TH')
_FIELD_VALUES = tuple(f'{field} PART FIELD' for field in _FIELDS) + ('PCB Footprint',)
_ILLEGAL_XML = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')
_PIN_FLAGS = ('IsLong', 'IsClock', 'IsDot', 'IsLeftPointing', 'IsRightPointing', 'IsNetStyle',
              'IsNoConnect', 'IsGlobal', 'IsNumberVisible')
_VIEW_FLAGS = ('IsPinNumbersVisible', 'IsPinNamesRotated', 'IsPinNamesVisible')
_PIN_NUMBER_ERROR = 'Capture 符号引脚编号为空或重复'
_MESSAGES = {
    'capture_power_by_name': '按引脚名识别为电源引脚',
    'capture_hidden_power_pin': '隐藏电源引脚在 Capture 中会按同名全局网络隐式连接',
    'capture_hidden_pin_shown': '非电源隐藏引脚已改为可见（Capture 只允许电源引脚隐藏）',
    'capture_pin_renamed': '重名的非电源引脚已加后缀',
    'capture_power_out': '电源输出引脚按通用电源引脚导出',
    'capture_pin_type_fallback': '不受支持的引脚电气类型按无源导出',
    'capture_quantized': '尺寸或坐标已舍入至 10 mil 单位',
    'capture_grid_shift': '符号单元已平移至引脚网格',
    'capture_pin_lengthened': '引脚已向外延长至 100 mil 网格',
    'capture_pin_jog': '引脚已移至 100 mil 网格并加接折线',
    'capture_pin_off_grid': '部分引脚仍不在 100 mil 网格上',
    'capture_rect_square_corners': '圆角矩形按直角绘制',
    'capture_stroke_width': '线宽按 Capture 细线绘制',
    'capture_text_rotation': '文字角度为非直角',
    'capture_text_approx': '文字位置和大小为估算值',
    'capture_pin_label_partial': '同一单元的引脚名称将统一显示',
    'capture_stacked_pins': '同号焊盘对应的引脚已叠放',
    'capture_alias_without_pin': '部分同号焊盘没有对应的符号引脚',
    'capture_property_skipped': '已跳过含非 ASCII 字符的属性名',
    'capture_property_ascii': '属性值已转换为 ASCII',
    'capture_property_truncated': '属性值已截断至 Capture 长度限制',
}


def _check_policy(policy):
    if policy not in ELECTRICAL_POLICIES:
        raise DownloadError('Capture 引脚电气类型策略不受支持')


def _pin_type_warnings(pin, policy):
    selected = cadence_common.effective_electrical(pin.electrical, pin.name) if policy == 'source' else policy
    warnings = []
    code = _PIN_TYPES.get(selected)
    if code is None:
        code = 4
        warnings.append('capture_pin_type_fallback')
    if not pin.visible:
        warnings.append('capture_hidden_power_pin' if code == 7 else 'capture_hidden_pin_shown')
    if selected == 'power_out':
        warnings.append('capture_power_out')
    if policy == 'source' and selected != pin.electrical:
        warnings.append('capture_power_by_name')
    return code, warnings


def capture_pin_type(pin, policy='source'):
    """Return the Capture type code and the primary warning code, if any."""
    _check_policy(policy)
    code, warnings = _pin_type_warnings(pin, policy)
    return code, warnings[0] if warnings else None


class _Report:
    def __init__(self, part):
        self.part = part
        self.entries = []
        self.once = set()
        self.max_error = Decimal(0)

    def add(self, code, item, *, severity='warning', once=False, **detail):
        if once and code in self.once:
            return
        if once:
            self.once.add(code)
        self.entries.append(dict(part=self.part, domain='symbol', target='capture', source_id=item.source_id,
                                 severity=severity, code=code, message=_MESSAGES[code], detail=detail))

    def units(self, mm):
        rounded = int((mm / CAPTURE_UNIT_MM).to_integral_value(rounding=ROUND_HALF_UP))
        self.max_error = max(self.max_error, abs(mm - rounded * CAPTURE_UNIT_MM))
        return rounded


def _clean(value):
    return _ILLEGAL_XML.sub('', value)


def _node(tag, **attributes):
    node = ET.Element(tag)
    ET.SubElement(node, 'Defn', {key: _clean(str(val)) for key, val in sorted(attributes.items())})
    return node


def _short_name(name):
    if len(name) > 31:
        return name[:24] + '_' + sha1(name.encode('ascii')).hexdigest()[:6]
    return name


def _package_name(name):
    return re.sub(r'_+', '_', re.sub(r'[^A-Za-z0-9_.-]', '_', name)).strip('_')


def _reserve_name(package, component, used):
    part = _package_name(component.part) or 'Part'
    base = package[0].get('name')
    name, index = base, 1
    while name.casefold() in used:
        serial = '' if index == 1 else f'_{index}'
        suffix = '_' + _short_name(part)[:29 - len(serial)] + serial
        name = base[:31 - len(suffix)] + suffix
        index += 1
    used.add(name.casefold())
    if name != base:
        package[0].set('name', name)
        for unit in package[1:]:
            unit[0].set('CellName', name + unit[0].get('CellName')[len(base):])


def _section(index):
    letters = ''
    while index:
        index, letter = divmod(index - 1, 26)
        letters = chr(65 + letter) + letters
    return letters


def _properties(component, symbol, ascii_safe, report):
    licence_name = 'Library Licence'
    properties = [(prop.name, prop.value, prop) for prop in symbol.properties
                  if prop.name not in {'name', 'pre', 'package'}]
    properties.extend((('Description', component.description, component), ('Source', component.source, component)))
    if not any(prop.name == 'Supplier Part' for prop in symbol.properties):
        properties.append(('Supplier Part', component.part, component))
    seen = {licence_name}
    for name, value, item in properties:
        name, value_clean = _clean(name), _clean(value)
        if not name or name in seen or not value_clean:
            continue
        if not name.isascii():
            report.add('capture_property_skipped', item, name=name)
            continue
        seen.add(name)
        if ascii_safe:
            value_clean, changed = cadence_common.ascii_safe(value_clean)
            if changed:
                report.add('capture_property_ascii', item, name=name, original=value)
        encoded = value_clean.encode('utf-16-le')
        if len(encoded) > 32767 * 2:
            report.add('capture_property_truncated', item, name=name)
            value_clean = encoded[:32767 * 2].decode('utf-16-le', errors='ignore')
        if value_clean:
            yield name, value_clean

    if symbol.licence:
        licence = _clean(symbol.licence)
        if len(licence.encode('utf-16-le')) > 32767 * 2:
            raise DownloadError('Capture 属性值超出长度限制：Library Licence')
        yield licence_name, licence


def _box(first, second):
    x1, x2 = sorted((first[0], second[0]))
    y1, y2 = sorted((first[1], second[1]))
    return dict(x1=x1, x2=x2, y1=y1, y2=y2)


def _line(first, second, style=0):
    return _node('Line', lineStyle=style, lineWidth=0,
                 x1=first[0], x2=second[0], y1=first[1], y2=second[1])


def _graphics(item, point, report, check):
    if not item.visible:
        return
    kind = item.kind
    if kind in ('text', 'rect', 'ellipse') and not item.points:
        raise DownloadError('Capture 符号图形缺少坐标')
    if kind == 'text':
        style, text = item.text_style, _clean(item.text)
        x, y = point(item.points[0].x, item.points[0].y)
        height = max(1, report.units(style.height))
        width = (3 * height * len(text) + 4) // 5
        left = x - {'start': 0, 'middle': width // 2, 'end': width}.get(item.justify, 0)
        top = y - height
        rotation = (item.rotation % 360 + 360) % 360
        if rotation % 90:
            report.add('capture_text_rotation', item, degrees=float(rotation))
        report.add('capture_text_approx', item, severity='info', once=True)
        node = _node('CommentText', locX=left, locY=top, name=text, textJustification=0,
                     x1=left, x2=left + width, y1=top, y2=y)
        node.append(_node('TextFont', charset=0, escapement=int(rotation * 10), height=-height,
                          italic=int(style.italic), name='Arial', orientation=0, weight=700 if style.bold else 400, width=0))
        yield node
        return
    line_style = _LINE_STYLES.get(item.stroke.style)
    if line_style is None:
        raise DownloadError('Capture 符号线型不受支持')
    if item.stroke.width != CAPTURE_UNIT_MM:
        report.add('capture_stroke_width', item, severity='info', once=True)
    fill = dict(fillStyle=int(item.fill.lower() in ('none', '#fff', '#ffffff')), hatchStyle=0,
                lineStyle=line_style, lineWidth=0)
    if kind in ('rect', 'ellipse'):
        center = item.points[0]
        x, y = center.x, center.y
        if kind == 'rect':
            if item.radius.x or item.radius.y:
                report.add('capture_rect_square_corners', item, severity='info')
            fill['fillStyle'] = 1
            yield _node('Rect', **fill, **_box(point(x, y), point(x + item.size.x, y + item.size.y)))
        else:
            rx, ry = item.radius.x, item.radius.y
            yield _node('Ellipse', **fill, **_box(point(x - rx, y - ry), point(x + rx, y + ry)))
        return
    paths = (graphic_paths(item, check) if kind == 'path'
             else [[(p.x, p.y) for p in item.points]])
    for contour in paths:
        vertices = [p for p, _ in groupby(point(decimal(x), decimal(y)) for x, y in contour)]
        polygon = kind == 'polygon' or (kind == 'path' and item.fill.lower() != 'none'
                                        and len(contour) > 1 and contour[0] == contour[-1])
        if polygon:
            if len(vertices) > 1 and vertices[0] == vertices[-1]:
                vertices.pop()
            if len(vertices) >= 3:
                node = _node('Polygon', **fill)
                node.extend(_node('PolygonPoint', x=x, y=y) for x, y in vertices)
                yield node
        else:
            yield from (_line(first, second, line_style) for first, second in pairwise(vertices))


def _graphic_points(node):
    attrs = node[0].attrib
    if node.tag == 'Polygon':
        yield from ((int(p[0].get('x')), int(p[0].get('y'))) for p in node[1:])
    else:
        yield int(attrs['x1']), int(attrs['y1'])
        yield int(attrs['x2']), int(attrs['y2'])
        if node.tag == 'CommentText':
            yield int(attrs['locX']), int(attrs['locY'])


def _display_prop(name, x, y):
    node = _node('SymbolDisplayProp', locX=x, locY=y, name=name, rotation=0, textJustification=0)
    node.extend((_node('PropFont', charset=0, escapement=0, height=-9, italic=0, name='',
                       orientation=0, weight=400, width=4),
                 _node('PropColor', val=48), _node('PropDispType', ValueIfValueExist=0, val=1)))
    return node


def _lib_part(unit, cell_name, props, value, ref, aliases, check, policy, report):
    def convert(x, y):
        return report.units(x), report.units(-y)

    pins, geometry, graphics = [], [], []
    for item in unit.items:
        if isinstance(item, Pin):
            check()
            hot, start = item.connection, item.body
            if (hot.x == start.x) == (hot.y == start.y):
                raise DownloadError(PIN_GEOMETRY_ERROR)
            pins.append(item)
            geometry.append(UnitPin(_clean(item.number), convert(hot.x, hot.y), convert(start.x, start.y)))
        else:
            graphics.append(item)
    result = align_unit(tuple(geometry))
    sx, sy = result.shift
    if sx or sy:
        report.add('capture_grid_shift', unit, severity='info', unit=unit.number, shift_mil=[10 * sx, 10 * sy])
    if result.lengthened:
        report.add('capture_pin_lengthened', unit, unit=unit.number,
                   pins=[dict(number=n, added_mil=10 * delta) for n, delta in result.lengthened])
    if result.jogs:
        report.add('capture_pin_jog', unit, unit=unit.number,
                   pins=[dict(number=n, offset_mil=10 * delta) for n, delta, _, _ in result.jogs])
    if result.off_grid:
        report.add('capture_pin_off_grid', unit, unit=unit.number, pins=list(result.off_grid))

    def shifted(x, y):
        gx, gy = convert(x, y)
        return gx + sx, gy + sy

    shapes = []
    for item in graphics:
        check()
        shapes.extend(_graphics(item, shifted, report, check))
    shapes.extend(_line(new, old) for _, _, new, old in result.jogs)
    points = [p for node in shapes for p in _graphic_points(node)]
    points.extend(p for pin in result.pins for p in (pin.hot, pin.start))
    xs, ys = zip(*(points or [(0, 0)]))
    names_visible = any(pin.name_visible for pin in pins)
    if names_visible and not all(pin.name_visible for pin in pins):
        report.add('capture_pin_label_partial', unit, unit=unit.number)
    lib_part = _node('LibPart', CellName=cell_name)
    view = _node('NormalView', suffix='.Normal')
    view.extend((_display_prop('Part Reference', min(xs), min(ys) - 10),
                 _display_prop('Value', min(xs), max(ys) + 10)))
    view.extend(_node('SymbolUserProp', name=name, val=val) for name, val in props)
    view.extend((_node('SymbolColor', val=48), _node('SymbolBBox', x1=min(xs), x2=max(xs), y1=min(ys), y2=max(ys))))
    view.extend(_node(tag, val=int(flag)) for tag, flag in
                zip(_VIEW_FLAGS, (any(pin.number_visible for pin in pins), True, names_visible)))
    view.extend((_node('ContentsLibName', name=''), _node('ContentsViewName', name=''),
                 _node('ContentsViewType', type=0), _node('PartValue', name=value), _node('Reference', name=ref)))
    view.extend(shapes)
    physical = _node('PhysicalPart')
    for pin, aligned in zip(pins, result.pins):
        code, warnings = _pin_type_warnings(pin, policy)
        name = _clean(pin.name) or aligned.number
        visible = int(pin.visible or code != 7)
        for warning in warnings:
            detail = dict(number=aligned.number, electrical=pin.electrical if policy == 'source' else policy)
            if warning in ('capture_power_by_name', 'capture_hidden_power_pin', 'capture_hidden_pin_shown'):
                detail['name'] = name
            report.add(warning, pin, **detail)
        for number in (aligned.number, *aliases.get(pin.number, ())):
            position = len(physical) - 1
            node = _node('SymbolPinScalar', hotptX=aligned.hot[0], hotptY=aligned.hot[1],
                         name=name, position=position, startX=aligned.start[0], startY=aligned.start[1],
                         type=code, visible=visible)
            flags = (True, pin.clock, pin.inverted, False, False, False, False, False, pin.number_visible)
            node.extend(_node(tag, val=int(flag)) for tag, flag in zip(_PIN_FLAGS, flags))
            view.append(node)
            physical.append(_node('PinNumber', number=number, position=position))
    lib_part.extend((view, physical))
    return lib_part


def _rename_pins(package, symbol, report):
    # The Allegro netlister's pstchip covers the whole Package, including all
    # units and stacked aliases. Keep names unique across that same scope.
    pins = package.findall('LibPart/NormalView/SymbolPinScalar/Defn')
    numbers = package.findall('LibPart/PhysicalPart/PinNumber/Defn')
    names = cadence_common.unique_pin_names([(pin.get('name'), pin.get('type') == '7') for pin in pins])
    renamed = []
    for pin, number, name in zip(pins, numbers, names, strict=True):
        original = pin.get('name')
        if original != name:
            pin.set('name', name)
            renamed.append(dict(number=number.get('number'), original=original, name=name))
    if renamed:
        report.add('capture_pin_renamed', symbol, renamed=renamed)


def symbol_package(component, name, check=lambda: None, *, electrical_policy='source', ascii_safe=True,
                   footprint_name='', pin_aliases=None) -> tuple[ET.Element, list[dict]]:
    """Convert one symbol to a Package and return its ordered diagnostics.

    An empty footprint name derives the default from IR. None omits the link.
    """
    symbol = CAPTURE.require(component, 'symbol')
    _check_policy(electrical_policy)
    report = _Report(component.part)
    numbers = [item.number for unit in symbol.units for item in unit.items if isinstance(item, Pin)]
    aliases = pad_number_aliases(component.footprint) if pin_aliases is None else pin_aliases
    stacked = {number: list(aliases[number]) for number in numbers if aliases.get(number)}
    unknown = {number: list(aliases[number]) for number in sorted(aliases.keys() - set(numbers)) if aliases[number]}
    emitted = [_clean(n) for n in numbers] + [_clean(a) for copies in stacked.values() for a in copies]
    if '' in emitted or len(emitted) != len(set(emitted)):
        raise DownloadError(_PIN_NUMBER_ERROR)
    if stacked:
        report.add('capture_stacked_pins', symbol, aliases=stacked)
    if unknown:
        report.add('capture_alias_without_pin', symbol, aliases=unknown)
    name = _short_name(_package_name(name) or _package_name(symbol.name) or _package_name(component.part) or 'Part')
    reference = re.sub(r'[^A-Za-z0-9_]', '', symbol.reference.rstrip('?0123456789')) or 'U'
    if footprint_name == '':
        source = component.footprint.name if component.footprint else component.footprint_name
        footprint_name = allegro_footprint_name(source, component.part) if source else ''
    multi = len(symbol.units) > 1
    package = _node('Package', alphabeticNumbering=int(multi), isHomogeneous=int(not multi), name=name,
                    pcbFootprint=footprint_name or '', pcbLib='', refdesPrefix=reference)
    props = tuple(_properties(component, symbol, ascii_safe, report))
    for index, unit in enumerate(symbol.units, 1):
        cell_name = name + (_section(index) if multi else '')
        package.append(_lib_part(unit, cell_name, props, component.title or symbol.name, reference,
                                 stacked, check, electrical_policy, report))
    _rename_pins(package, symbol, report)
    if report.max_error > CAPTURE_UNIT_MM * Decimal('0.000001'):
        report.add('capture_quantized', symbol, max_error_mm=float(report.max_error))
    return package, report.entries


@traced('export.capture_library', lambda components, *a, **kw: {'count': len(components)}, level='INFO')
def build_capture_library(components, library_name, check=lambda: None, *, electrical_policy='source',
                          ascii_safe=True, footprint_names=None, pin_aliases=None) -> tuple[bytes | None, dict, list[dict]]:
    """Build a library; optional footprint names and pin alias maps are keyed by part."""
    root = _node('Lib', name=library_name)
    if not root[0].get('name'):
        raise DownloadError('Capture 库名称不能为空')
    root.attrib.update({'xmlns:xsi': 'http://www.w3.org/2001/XMLSchema-instance',
                        'xsi:noNamespaceSchemaLocation': 'olb.xsd'})
    defaults = _node('DefaultValues')
    defaults.extend(_node('DefaultPartFieldMapping', index=i, val=val) for i, val in enumerate(_FIELD_VALUES, 1))
    root.append(defaults)
    footprint_names = {part: name or None for part, name in (footprint_names or {}).items()}
    pin_aliases = pin_aliases or {}
    errors, report, used = {}, [], set()
    for component in components:
        check()
        try:
            package, entries = symbol_package(component, '', check, electrical_policy=electrical_policy,
                ascii_safe=ascii_safe, footprint_name=footprint_names.get(component.part, ''),
                pin_aliases=pin_aliases.get(component.part))
        except DownloadError as exc:
            record_error(exc, 'export.capture_conversion_failed', part=safe_part(component.part), format=FORMAT, stage='convert')
            errors[(component.part, FORMAT)] = str(exc)
            continue
        _reserve_name(package, component, used)
        root.append(package)
        report.extend(entries)
        warnings = list(dict.fromkeys(e['code'] for e in entries if e['severity'] == 'warning'))
        if warnings:
            log_event('WARNING', 'export.approximation', part=safe_part(component.part), target='capture', warnings=warnings)
    if len(root) == 2:
        return None, errors, report
    ET.indent(root, space='  ')
    payload = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding='utf-8') + b'\n'
    return payload, errors, report


def conversion_warnings(report, part) -> tuple[str, ...]:
    """Return warning messages for a part, once per code, in report order."""
    warnings = {}
    for entry in report:
        if entry['part'] == part and entry['severity'] == 'warning':
            warnings.setdefault(entry['code'], entry['message'])
    return tuple(warnings.values())


_FONT_ATTRS = 'charset escapement height italic name orientation weight width'
_BOX_ATTRS = 'x1 x2 y1 y2'
_STROKE_ATTRS = 'lineStyle lineWidth'
_FILL_ATTRS = 'fillStyle hatchStyle ' + _STROKE_ATTRS
_DEFN_ATTRS = {
    **dict.fromkeys(('Lib', 'ContentsLibName', 'ContentsViewName', 'PartValue', 'Reference'), 'name'),
    **dict.fromkeys(('DefaultValues', 'PhysicalPart'), ''),
    **dict.fromkeys((*_PIN_FLAGS, *_VIEW_FLAGS, 'SymbolColor', 'PropColor'), 'val'),
    'DefaultPartFieldMapping': 'index val',
    'Package': 'alphabeticNumbering isHomogeneous name pcbFootprint pcbLib refdesPrefix',
    'LibPart': 'CellName',
    'NormalView': 'suffix',
    'SymbolDisplayProp': 'locX locY name rotation textJustification',
    'PropFont': _FONT_ATTRS,
    'PropDispType': 'ValueIfValueExist val',
    'SymbolUserProp': 'name val',
    'SymbolBBox': _BOX_ATTRS,
    'ContentsViewType': 'type',
    'Line': f'{_STROKE_ATTRS} {_BOX_ATTRS}',
    'Rect': f'{_FILL_ATTRS} {_BOX_ATTRS}',
    'Ellipse': f'{_FILL_ATTRS} {_BOX_ATTRS}',
    'Polygon': _FILL_ATTRS,
    'PolygonPoint': 'x y',
    'CommentText': f'locX locY name textJustification {_BOX_ATTRS}',
    'TextFont': _FONT_ATTRS,
    'SymbolPinScalar': 'hotptX hotptY name position startX startY type visible',
    'PinNumber': 'number position',
}
_GRAPHICS = frozenset(('Line', 'Rect', 'Ellipse', 'Polygon', 'CommentText'))
_NESTED = {
    'Lib', 'DefaultValues', 'Package', 'LibPart', 'NormalView', 'PhysicalPart',
    'SymbolDisplayProp', 'Polygon', 'CommentText', 'SymbolPinScalar',
}
_COORDS = frozenset('locX locY x y x1 x2 y1 y2 hotptX hotptY startX startY'.split())
_FLAGS = frozenset((*_PIN_FLAGS, *_VIEW_FLAGS))


def _xml_require(condition, where):
    if not condition:
        raise DownloadError('Capture Library XML 结构无效：' + where)


def _children_are(node, *tags):
    _xml_require(tuple(c.tag for c in node[1:]) == tags, node.tag)


def _validate_view(view, physical, numbers):
    _xml_require(view[0].get('suffix') == '.Normal', view.tag)
    children = view[1:]
    display = children[:2]
    _xml_require([p.tag for p in display] == ['SymbolDisplayProp'] * 2
                 and [p[0].get('name') for p in display] == ['Part Reference', 'Value'], view.tag)
    for prop in display:
        _children_are(prop, 'PropFont', 'PropColor', 'PropDispType')
    index = 2
    while index < len(children) and children[index].tag == 'SymbolUserProp':
        index += 1
    header = ('SymbolColor', 'SymbolBBox', *_VIEW_FLAGS, 'ContentsLibName', 'ContentsViewName',
              'ContentsViewType', 'PartValue', 'Reference')
    _xml_require(tuple(c.tag for c in children[index:index + len(header)]) == header, view.tag)
    x1, x2, y1, y2 = (int(children[index + 1][0].get(key)) for key in _BOX_ATTRS.split())
    _xml_require(x1 <= x2 and y1 <= y2, 'SymbolBBox')
    graphics_end = index + len(header)

    def inside(points):
        _xml_require(all(x1 <= x <= x2 and y1 <= y <= y2 for x, y in points), 'SymbolBBox')

    while graphics_end < len(children) and children[graphics_end].tag in _GRAPHICS:
        graphic = children[graphics_end]
        if graphic.tag == 'Polygon':
            _xml_require(len(graphic) >= 4 and all(p.tag == 'PolygonPoint' for p in graphic[1:]), 'Polygon')
        elif graphic.tag == 'CommentText':
            _children_are(graphic, 'TextFont')
        inside(_graphic_points(graphic))
        graphics_end += 1
    pins = children[graphics_end:]
    _children_are(physical, *('PinNumber' for _ in pins))
    off_grid = 0
    for index, (pin, number) in enumerate(zip(pins, physical[1:])):
        _xml_require(pin.tag == 'SymbolPinScalar', view.tag)
        _children_are(pin, *_PIN_FLAGS)
        attrs, mapping = pin[0].attrib, number[0].attrib
        _xml_require(attrs['position'] == mapping['position'] == str(index), 'PinNumber position')
        _xml_require(attrs['type'] in tuple('01234567') and attrs['visible'] in ('0', '1'), 'SymbolPinScalar')
        _xml_require(attrs['visible'] == '1' or attrs['type'] == '7', 'SymbolPinScalar visible')
        n = mapping['number']
        _xml_require(n and n not in numbers, 'PinNumber number')
        numbers.add(n)
        hot = int(attrs['hotptX']), int(attrs['hotptY'])
        start = int(attrs['startX']), int(attrs['startY'])
        UnitPin(n, hot, start).axis  # Reject diagonal or zero-length pins.
        inside((hot, start))
        off_grid += any(coord % GRID for coord in hot)
    return off_grid


def validate_capture_xml(payload: bytes) -> list[dict]:
    """Check the Capture structure and return package, unit, pin and grid counts."""
    try:
        root = ET.fromstring(payload)
        _xml_require(root.tag == 'Lib' and root.attrib == {_SCHEMA: 'olb.xsd'}, 'Lib')
        for node in root.iter():
            _xml_require(not (node.text or '').strip() and not (node.tail or '').strip(), node.tag)
            if node.tag == 'Defn':
                continue
            _xml_require(node.tag in _DEFN_ATTRS and (node is root or not node.attrib), node.tag)
            _xml_require(len(node) > 0 and node[0].tag == 'Defn' and not len(node[0]) and
                         all(child.tag != 'Defn' for child in node[1:]), node.tag)
            attrs = node[0].attrib
            _xml_require(attrs.keys() == set(_DEFN_ATTRS[node.tag].split()), node.tag + ' Defn')
            _xml_require(node.tag in _NESTED or len(node) == 1, node.tag)
            if node.tag in _FLAGS:
                _xml_require(attrs['val'] in ('0', '1'), node.tag)
            for key in attrs.keys() & _COORDS:
                _xml_require(re.fullmatch(r'[+-]?[0-9]+', attrs[key]), node.tag + ' ' + key)
                int(attrs[key])
        _xml_require(root[0].get('name') and len(root) >= 3 and root[1].tag == 'DefaultValues', 'Lib')
        defaults = root[1]
        _children_are(defaults, *('DefaultPartFieldMapping' for _ in _FIELD_VALUES))
        for index, (field, value) in enumerate(zip(defaults[1:], _FIELD_VALUES), 1):
            _xml_require(field[0].attrib == {'index': str(index), 'val': value}, field.tag)
        summaries, seen = [], set()
        for package in root[2:]:
            _xml_require(package.tag == 'Package' and len(package) > 1, 'Package')
            attrs, units = package[0].attrib, len(package) - 1
            name, multi = attrs['name'], units > 1
            _xml_require(name and name.casefold() not in seen, 'Package name')
            seen.add(name.casefold())
            _xml_require(attrs['alphabeticNumbering'] == str(int(multi))
                         and attrs['isHomogeneous'] == str(int(not multi)), 'Package 单元类型')
            numbers, off_grid = set(), 0
            for index, part in enumerate(package[1:], 1):
                cell_name = name + (_section(index) if multi else '')
                _xml_require(part.tag == 'LibPart' and part[0].get('CellName') == cell_name, 'LibPart')
                _children_are(part, 'NormalView', 'PhysicalPart')
                off_grid += _validate_view(part[1], part[2], numbers)
            pin_names = package.findall('LibPart/NormalView/SymbolPinScalar/Defn')
            non_power = [pin.get('name').casefold() for pin in pin_names if pin.get('type') != '7']
            power = {pin.get('name').casefold() for pin in pin_names if pin.get('type') == '7'}
            _xml_require(len(non_power) == len(set(non_power)) and power.isdisjoint(non_power), 'SymbolPinScalar name')
            summaries.append(dict(name=name, units=units, pins=len(numbers), off_grid_pins=off_grid))
        return summaries
    except (ET.ParseError, ValueError, LookupError) as exc:
        raise DownloadError('Capture Library XML 结构无效') from exc
