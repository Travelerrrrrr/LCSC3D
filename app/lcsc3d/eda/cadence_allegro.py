"""Allegro package symbols for the fixed SKILL runtime (format 1).

The single quoted lcsc3d_package list starts with an integer version and a
package name. Its remaining elements are keyed lists:

  units: unit name, accuracy
  extents: xmin ymin xmax ymax
  padstacks: (name drill ((layer type figure w h ox oy) ...)) ...
    drill: nil, (CIRCLE_DRILL plating diameter), or (OVAL_SLOT plating w h)
  pins: (number-or-nil padstack x y rotation) ...
  shapes: (layer filled (x y) ...) ...
  lines: (layer width (x y) ...) ...
  texts: (layer text x y rotation textblock justify mirrored) ...
  place_bound: xmin ymin xmax ymax height-max-or-nil height-min-or-nil
  step: file ox oy oz rx ry rz, or nil

Coordinates are package-local mm (Y up), except padstack sizes and offsets,
which use the unrotated copper axes. Angles are in degrees. Polygon vertices
in the IR are already in package coordinates. STEP filenames are relative to
Allegro's steppath. Run in the output allegro directory using
`allegro -nograph -symbol package <psm> -s <psm>.scr`. A saved drawing can
also be compiled with `allegro_batch create_sym`.
"""

from dataclasses import dataclass, replace
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import hashlib
import json
import logging
import math
from pathlib import Path
import re

from lcsc3d.core.app_logging import log_event, safe_part, traced
from lcsc3d.core.errors import DownloadError
from lcsc3d.eda.eda_geometry import polygon_anchor
from lcsc3d.eda.eda_ir import Graphic, Pad, Point, Via, check_extensions, decimal, rotate, xy
from lcsc3d.eda.eda_targets import TargetCapabilities
from lcsc3d.eda.kicad import BODY_LAYERS, TOLERANCE, contours, ellipse
from lcsc3d.models.model_export import resolved_models
from lcsc3d.models.model_geometry import euler_xyz, reference_local_extent


FORMAT_VERSION = 1
RUNTIME_VERSION = '1'
RUNTIME_FILE = 'lcsc3d_runtime.il'
ALLEGRO = TargetCapabilities(
    'Allegro 17.4+', ('package SKILL data 1',),
    frozenset({'local-mm-y-up', 'symbol-units', 'pad-copper-drill', 'through-vias',
               'model-placement', 'model-direct-placement', 'model-source-anchor'}),
    frozenset(),
    frozenset({'rect', 'ellipse', 'polyline', 'polygon', 'path', 'region', 'text'}),
    frozenset({'rect', 'ellipse', 'oval', 'octagon', 'polygon'}), model_placement=True,
)

_LOG = logging.getLogger(__name__)
_GRID = D('0.000001')
_PKG = 'PACKAGE GEOMETRY/'
_COPPER = {'top_copper': 'TOP', 'bottom_copper': 'BOTTOM'}
_LAYERS = {
    **{layer: 'ETCH/' + side for layer, side in _COPPER.items()},
    'top_silk': _PKG + 'SILKSCREEN_TOP',
    'bottom_silk': _PKG + 'SILKSCREEN_BOTTOM',
    'top_paste': _PKG + 'PASTEMASK_TOP',
    'top_assembly': _PKG + 'ASSEMBLY_TOP',
    **dict.fromkeys(BODY_LAYERS, _PKG + 'ASSEMBLY_TOP'),
}
_CIRCLE, _SQUARE, _RECTANGLE, _OBLONG_X, _OBLONG_Y = (
    'CIRCLE', 'SQUARE', 'RECTANGLE', 'OBLONG_X', 'OBLONG_Y')
# Default drawing text blocks, with nominal heights in mm.
_TEXT_BLOCKS = (('1', D('1.27')), ('2', D('1.524')), ('3', D('1.778')), ('4', D('2.032')))
_ZERO = D(0)
_RESERVED_NAMES = {Path(RUNTIME_FILE).stem, 'con', 'prn', 'aux', 'nul',
                   *(f'{prefix}{i}' for prefix in ('com', 'lpt') for i in range(1, 10))}


@dataclass(frozen=True)
class AllegroOptions:
    step_rz_sign: int = 1
    attach_step: bool = True
    place_bound_margin: D = D('0.25')

    def __post_init__(self):
        if type(self.step_rz_sign) is not int or self.step_rz_sign not in (-1, 1):
            raise DownloadError('Allegro STEP 的 Z 轴旋转符号必须为 +1 或 -1')
        if type(self.attach_step) is not bool:
            raise DownloadError('Allegro STEP 关联选项必须为布尔值')
        margin = decimal(self.place_bound_margin)
        if margin < 0:
            raise DownloadError('Allegro 占位边距不能为负数')
        object.__setattr__(self, 'place_bound_margin', margin)


@dataclass(frozen=True)
class AllegroPackage:
    name: str
    data_il: bytes
    script_scr: bytes
    step_files: tuple[tuple[str, bytes], ...]  # (artifact path, STEP payload)
    report: dict


def runtime_source() -> bytes:
    """Read the fixed ASCII runtime shipped beside this module."""
    return (Path(__file__).with_name('cadence_runtime') / RUNTIME_FILE).read_bytes()


def package_name(footprint_name):
    """Return a filesystem-safe package symbol name of at most 31 characters."""
    safe = re.sub(r'[^a-z0-9_-]', '_', footprint_name.lower(), flags=re.ASCII) or 'package'
    if safe != footprint_name or len(safe) > 31 or safe in _RESERVED_NAMES:
        suffix = hashlib.sha256(footprint_name.encode('utf-8')).hexdigest()[:6]
        safe = safe[:24] + '_' + suffix
    return safe


def _number(value):
    rounded = decimal(value).quantize(_GRID)
    return format(rounded, 'f').rstrip('0').rstrip('.') if rounded else '0'


def _ascii(value):
    if not value.isascii():
        raise DownloadError('Allegro SKILL 只支持 ASCII 字符')
    return value


def _string(value):
    _ascii(value)
    if any(ord(ch) < 32 and ch != '\n' or ord(ch) == 127 for ch in value):
        raise DownloadError('Allegro SKILL 字符串包含不支持的控制字符')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n') + '"'


def _form(*atoms):
    return '(' + ' '.join(atoms) + ')'


def _point(point):
    return _form(_number(point.x), _number(point.y))


def _entry(part, source_id, code, message, *, severity='warning', **details):
    return dict(part=part, domain='allegro', source_id=source_id, severity=severity,
                code=code, message=message, **details)


def _report(runtime, options):
    return dict(target='allegro', beta=True, min_allegro='17.4',
                format_version=FORMAT_VERSION, runtime_version=RUNTIME_VERSION,
                runtime_sha256=hashlib.sha256(runtime).hexdigest(),
                policies={'duplicate_pad_numbers': 'rename_suffix',
                          'step_rz_sign': options.step_rz_sign,
                          'step_pending_hardware_verification': True,
                          'attach_step': options.attach_step,
                          'place_bound_margin_mm': _number(options.place_bound_margin)},
                packages=[], entries=[])


def report_json(report) -> bytes:
    return (json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')


def _electrical(pad):
    return not pad.mechanical_hole and (not pad.drill or pad.plated)


def allegro_pin_numbers(footprint, *, check=lambda: None):
    """Return (source number, Allegro number) for every Pad in IR order.

    An empty assignment represents an unnumbered pin. Reserve all explicit
    source numbers before assigning any suffixes, including IDs seen later.
    """
    pads = []
    reserved = set()
    for item in footprint.items:
        check()
        if isinstance(item, Pad):
            pads.append(item)
            if item.number:
                reserved.add(item.number)
    assigned = set()
    counters = {}
    result = []
    for pad in pads:
        check()
        number = pad.number if _electrical(pad) else ''
        if number and number in assigned:
            suffix = counters.get(number, 2)
            while f'{number}_{suffix}' in reserved:
                check()
                suffix += 1
            counters[number] = suffix + 1
            number = f'{number}_{suffix}'
        if number:
            assigned.add(number)
            reserved.add(number)
        result.append((pad.number, number))
    return tuple(result)


def _duplicate_message(original, assigned):
    return f'Allegro 重复焊盘编号 {original} 已重命名为 {assigned}'


def conversion_warnings(component, *, check=lambda: None):
    """Return warnings about pin-number changes without resolving STEP resources."""
    if component.footprint is None:
        return ()
    return tuple(_duplicate_message(original, assigned)
                 for original, assigned in allegro_pin_numbers(component.footprint, check=check)
                 if assigned and original != assigned)


def _drill(pad):
    if not pad.drill:
        if pad.slot_length or pad.mechanical_hole:
            raise DownloadError('Allegro 机械孔或槽孔缺少有效钻孔直径')
        return None
    plating = 'PLATED' if pad.plated and not pad.mechanical_hole else 'NON_PLATED'
    if D(_number(pad.drill)) <= 0:
        raise DownloadError('Allegro 钻孔尺寸低于输出精度')
    if not pad.slot_length:
        return 'CIRCLE_DRILL', plating, pad.drill
    if pad.slot_length < pad.drill:
        raise DownloadError('Allegro 槽孔长度小于孔径')
    angle = abs((pad.rotation - pad.drill_rotation) % 180)
    if angle not in (0, 90):
        raise DownloadError('Allegro 槽孔与焊盘的相对角度必须为 0 或 90 度')
    axes = (pad.drill, pad.slot_length) if angle == 90 else (pad.slot_length, pad.drill)
    return ('OVAL_SLOT', plating, *axes)


def _figure(shape, w, h):
    if shape == 'ellipse':
        return _CIRCLE
    if shape == 'oval':
        return _OBLONG_X if w >= h else _OBLONG_Y
    return _SQUARE if w == h else _RECTANGLE


def _aperture(layers, layer, shape, w, h, offset):
    w, h = D(_number(w)), D(_number(h))
    if min(w, h) > 0:
        layers.append((layer, 'REGULAR', _figure(shape, w, h), w, h, offset.x, offset.y))


def _padstack(drill, layers):
    drill_wire = 'nil' if drill is None else _form(*drill[:2], *map(_number, drill[2:]))
    layer_wire = _form(*(_form(_string(layer), pad_type, figure, *map(_number, dimensions))
                         for layer, pad_type, figure, *dimensions in layers))
    definition = (drill_wire, layer_wire)
    digest = hashlib.sha256(_form(*definition).encode('ascii')).hexdigest()[:6]
    kind = 's' if drill is None else 't' if drill[1] == 'PLATED' else 'm'
    if layers:
        _, _, figure, w, h, *_ = layers[0]
        dimensions = f'{round(w*100):03d}'
        if w != h:
            dimensions += f'x{round(h*100):03d}'
        prefix = kind + '_' + figure[0].lower() + dimensions
    else:
        prefix = kind + '_hole'
    # Both package and library builds reject a collision in the output set.
    return prefix[:13] + '_' + digest, definition


def _shift(point, offset):
    return Point(point.x + offset.x, point.y + offset.y)


def _axis_extent(center, shape, w, h, rotation):
    """Opposite bounding-box corners of a rotated native copper or hole."""
    angle = math.radians(float(rotation % 360))
    c, s = D(str(abs(math.cos(angle)))), D(str(abs(math.sin(angle))))
    if shape == 'ellipse':
        x = y = w / 2
    elif shape == 'oval':
        r, length = min(w, h) / 2, abs(w - h) / 2
        x, y = (r + length*c, r + length*s) if w >= h else (r + length*s, r + length*c)
    else:
        x, y = (w*c + h*s) / 2, (w*s + h*c) / 2
    return Point(center.x-x, center.y-y), Point(center.x+x, center.y+y)


def _vertices(pad, center, check):
    if pad.shape == 'polygon':
        return pad.vertices
    w, h = pad.size.x / 2, pad.size.y / 2
    if pad.shape == 'ellipse':
        local = ellipse(Point(), Point(w, h))
    else:
        # Match Altium and eda_geometry recognition's 45-degree min(size)/4
        # chamfer. KiCad's stretched regular octagon uses a different cut.
        cut = min(w, h) / 2
        local = [Point(x, y) for x, y in (
            (-w+cut, -h), (w-cut, -h), (w, -h+cut), (w, h-cut),
            (w-cut, h), (-w+cut, h), (-w, h-cut), (-w, -h+cut))]
    result = []
    for vertex in local:
        check()
        result.append(_shift(rotate(vertex, pad.rotation), center))
    return result


def _clean_points(points, check):
    result = []
    for point in points:
        check()
        if not result or (point.x, point.y) != (result[-1].x, result[-1].y):
            result.append(point)
    return result


def _open_polygon(points):
    return points[:-1] if points and (points[0].x, points[0].y) == (points[-1].x, points[-1].y) else points


def _cross(a, b):
    return a.x*b.y - a.y*b.x


def _area(points):
    return sum(_cross(a, b) for a, b in zip(points, points[1:] + points[:1]))


def _offset_polygon(points, margin, check):
    """Offset intersections of adjacent edges along their outward normals.

    This vertex-normal approximation is for small aperture margins. A
    contraction that reverses an edge or collapses the outline is dropped.
    """
    if not margin:
        return points
    normals = []
    winding = 1 if _area(points) > 0 else -1
    for a, b in zip(points, points[1:] + points[:1]):
        check()
        dx, dy = b.x-a.x, b.y-a.y
        length = (dx*dx + dy*dy).sqrt()
        normals.append((winding*dy/length, -winding*dx/length))
    result = []
    for i, point in enumerate(points):
        check()
        px, py = normals[i-1]
        nx, ny = normals[i]
        dot = 1 + px*nx + py*ny
        if dot < D('0.000001'):
            raise DownloadError('Allegro 异形焊盘的边缘无法偏移')
        result.append(Point(point.x + margin*(px+nx)/dot, point.y + margin*(py+ny)/dot))
    if margin < 0:
        for i, point in enumerate(points):
            check()
            a, b = result[i-1], result[i]
            prev = points[i-1]
            if (point.x-prev.x)*(b.x-a.x) + (point.y-prev.y)*(b.y-a.y) <= 0:
                return []
        if _area(result)*winding <= 0:
            return []
    return result


def _add_pad(pad, number, append_entry, shapes, bound, check):
    if pad.layer not in ('top_copper', 'bottom_copper', 'all_copper'):
        raise DownloadError('Allegro 焊盘只支持顶层、底层或全铜层')
    if pad.drill < 0 or (not pad.mechanical_hole and min(pad.size.x, pad.size.y) <= 0):
        raise DownloadError('Allegro 焊盘或钻孔尺寸无效')
    if pad.drill and pad.layer != 'all_copper':
        raise DownloadError('Allegro 不支持单面铜层的钻孔焊盘')
    if not pad.drill and pad.layer == 'all_copper':
        raise DownloadError('Allegro 不支持无孔的全铜层焊盘')
    w, h = pad.size.x, pad.size.y
    drill = _drill(pad)
    center = pad.center if drill else pad.copper_center
    copper = pad.copper_center
    offset = Point()
    hole_axes = ()
    if drill:
        hole_axes = (drill[2],)*2 if drill[0] == 'CIRCLE_DRILL' else drill[2:]
        hole_shape = 'ellipse' if drill[0] == 'CIRCLE_DRILL' else 'oval'
        bound.extend(_axis_extent(center, hole_shape, *hole_axes, pad.rotation))
        delta = Point(copper.x-center.x, copper.y-center.y)
        if math.hypot(*xy(delta)) > TOLERANCE and not pad.mechanical_hole:
            offset = rotate(delta, -pad.rotation)
            append_entry(pad.source_id, 'allegro_pad_offset', '焊盘铜偏移按局部坐标输出，待实机验证',
                         offset_mm=[_number(offset.x), _number(offset.y)])
        else:
            copper = center

    faces = ('TOP', 'BOTTOM') if drill else (_COPPER[pad.layer],)
    regular = ('TOP', 'DEFAULT_INTERNAL', 'BOTTOM') if drill else faces
    raw_shape = pad.shape
    custom = raw_shape in ('polygon', 'octagon') or raw_shape == 'ellipse' and w != h
    no_copper = pad.mechanical_hole or (
        drill and not pad.plated and raw_shape == hole_shape and (w, h) == hole_axes and offset == Point())
    if no_copper:
        regular = ()
        w, h = hole_axes
        raw_shape = hole_shape
        custom = False

    layers = []
    if custom:
        vertices = _open_polygon(_clean_points(_vertices(pad, copper, check), check))
        if len(vertices) < 3 or not _area(vertices):
            raise DownloadError('Allegro 异形焊盘缺少有效铜轮廓')
        anchor, clearance = polygon_anchor([xy(v) for v in vertices], xy(center),
                                           tolerance=TOLERANCE, check_cancelled=check)
        if drill and anchor != xy(center):
            raise DownloadError('Allegro 异形焊盘的钻孔中心不在铜区域内')
        if not drill:
            center = Point(*(decimal(v) for v in anchor))
        diameter = min(decimal(2*clearance), w, h)
        if diameter < D('0.000002'):
            raise DownloadError('Allegro 异形焊盘缺少可靠的电气锚点')
        for layer in regular:
            _aperture(layers, layer, 'ellipse', diameter, diameter, Point())
        for face in faces:
            shapes.append(('ETCH/' + face, True, vertices))
        bound.extend(vertices)
        for kind, margin in (('SOLDERMASK', pad.solder_margin), ('PASTEMASK', pad.paste_margin)):
            if drill and kind == 'PASTEMASK':
                continue
            outline = _offset_polygon(vertices, margin, check)
            if outline:
                clearance_diameter = diameter + 2*margin
                # The standalone outline controls the aperture. Limit the
                # padstack aperture to the same small circular anchor.
                aperture = min(diameter, clearance_diameter)
                for face in faces:
                    layer = kind + '_' + face
                    _aperture(layers, layer, 'ellipse', aperture, aperture, Point())
                    shapes.append((_PKG + layer, True, outline))
                if kind == 'SOLDERMASK':
                    bound.extend(outline)
        append_entry(pad.source_id, 'cadence_custom_pad_degraded',
                     '异形焊盘按圆形锚点和独立铜图形输出，待验证网络继承')
    else:
        for layer in regular:
            _aperture(layers, layer, raw_shape, w, h, offset)
        if regular and not layers:
            raise DownloadError('Allegro 焊盘尺寸低于输出精度')
        mask = pad.solder_margin*2
        for face in faces:
            _aperture(layers, 'SOLDERMASK_' + face, raw_shape, w+mask, h+mask, offset)
        if not drill:
            paste = pad.paste_margin*2
            _aperture(layers, 'PASTEMASK_' + faces[0], raw_shape, w+paste, h+paste, offset)
        growth = max(mask, _ZERO)
        bound.extend(_axis_extent(copper, raw_shape, w+growth, h+growth, pad.rotation))
    stack, definition = _padstack(drill, layers)
    pin = (number or None, stack, center, pad.rotation)
    return stack, definition, pin


def _add_graphic(item, append_entry, shapes, lines, texts, bound, check):
    if not item.visible:
        return
    if item.layer == 'documentation':
        append_entry(item.source_id, 'allegro_documentation_skipped', 'Allegro 跳过文档图层', severity='info')
        return
    if item.layer.startswith('inner_copper'):
        raise DownloadError('Allegro 封装不支持内铜层图元')
    if item.kind == 'region' and item.region_type not in ('solid', 'cutout', 'npth'):
        raise DownloadError('Allegro 不支持区域类型：' + item.region_type)
    is_outline = item.layer == 'outline'
    keepout = is_outline or item.kind == 'region' and item.region_type == 'npth'
    target = _PKG + 'DIMENSION' if keepout else _LAYERS.get(item.layer)
    if target is None:
        raise DownloadError('Allegro 不支持图层：' + item.layer)
    if item.kind == 'text':
        if not item.points or item.justify not in ('start', 'middle', 'end'):
            raise DownloadError('Allegro 文字位置或对齐方式无效')
        block = min(_TEXT_BLOCKS, key=lambda entry: abs(entry[1] - item.text_style.height))[0]
        justify = {'start': 'left', 'middle': 'center', 'end': 'right'}[item.justify]
        texts.append((target, item.text, item.points[0], item.rotation, block, justify, item.mirrored))
        append_entry(item.source_id, 'cadence_text_font_lost', '文字字体和样式由 Allegro 文字块替代')
        return
    if keepout:
        append_entry(item.source_id, 'allegro_outline_keepout', '板框或非金属化区域按走线禁布区输出，请检查')
    if item.kind in ('rect', 'ellipse') and not item.points:
        raise DownloadError('Allegro 矩形或椭圆缺少位置')
    if item.stroke.width < 0:
        raise DownloadError('Allegro 图元线宽不能为负数')
    assembly = target == _PKG + 'ASSEMBLY_TOP'
    cutout = item.kind == 'region' and item.region_type == 'cutout'
    if cutout and not (assembly or keepout):
        raise DownloadError('Allegro 不支持此图层的挖空区域：' + item.layer)
    filled = not (assembly or keepout) and (item.fill != 'none' or item.kind == 'region')
    paths = contours(item, check)
    if not paths:
        raise DownloadError('Allegro 封装图元缺少路径')
    for path in paths:
        check()
        vertices = _clean_points(path, check)
        if len(vertices) < 2:
            raise DownloadError('Allegro 封装图元缺少顶点')
        if item.layer in BODY_LAYERS:
            bound.extend(vertices)
        if keepout or filled:
            outline = _open_polygon(vertices)
            if len(outline) < 3 or not _area(outline):
                raise DownloadError('Allegro 填充或禁布区域缺少有效轮廓')
            shapes.append(('ROUTE KEEPOUT/ALL' if keepout else target, True, outline))
        if is_outline or (not keepout and (not filled or item.kind != 'region' and item.stroke.width > 0)):
            if item.kind in ('polygon', 'region') or keepout:
                vertices = _open_polygon(vertices) + vertices[:1]
            width = item.stroke.width or D('0.05')
            lines.append((target, width, vertices))


def _model_data(component, options, model_assets, append_entry, bound, check):
    primary = component.models[0] if component.models else None
    for extra in component.models[1:]:
        check()
        append_entry(extra.source_id, 'allegro_extra_model_skipped', 'Allegro 仅关联第一个主模型')
    step, step_files, height = ('nil',), (), {}
    extent = None
    reason = 'no_model' if primary is None else 'no_reference_extent'
    if primary is not None and primary.transform:
        check()
        asset = next(a for a in component.model_assets if a.sha256 == primary.asset_id)
        check_extensions(primary)
        check_extensions(asset)
        if asset.reference_extent:
            # A point has no reference geometry. A planar extent can still
            # describe standoff and a usable XY projection.
            if asset.reference_extent[:3] != asset.reference_extent[3:]:
                extent = reference_local_extent(primary.transform, asset.reference_extent)
            if extent is not None:
                try:
                    extent = tuple(decimal(value) for value in extent)
                except DownloadError:
                    extent = None
            reason = 'invalid_extent' if extent is None else None
        if primary.scale != (1, 1, 1):
            raise DownloadError('Allegro STEP 只支持原始尺寸，不支持缩放')
        if options.attach_step:
            _, _, raw = next(resolved_models(replace(component, models=(primary,)), model_assets))
            transform = primary.transform
            rotation = tuple(transform[i:i+3] for i in (0, 4, 8))
            rx, ry, rz = euler_xyz(rotation)
            filename = asset.sha256 + '.step'
            step = (_string(filename), *map(_number, (transform[3], transform[7], transform[11],
                                                       rx, ry, rz*options.step_rz_sign)))
            step_files = (('step/' + filename, raw),)
    elif primary is not None and options.attach_step:
        append_entry(primary.source_id, 'allegro_model_unresolved', '主模型放置尚未解析，已跳过 STEP 关联')
    if extent is not None:
        xmin, ymin, zmin, xmax, ymax, zmax = extent
        bound.extend((Point(xmin, ymin), Point(xmax, ymax)))
        height = {'source': 'reference_extent', 'max_mm': _number(zmax)}
        if D(_number(zmin)) > 0:
            height['min_mm'] = _number(zmin)
    else:
        height['reason'] = reason
        append_entry(primary.source_id if primary is not None else '', 'package_height_unknown',
                     '缺少有效模型参考外框，未设置封装高度', reason=reason)
    return step, step_files, height


def _bbox(points, margin, check):
    xmin = ymin = xmax = ymax = _ZERO
    for i, point in enumerate(points):
        check()
        if i == 0:
            xmin = xmax = point.x
            ymin = ymax = point.y
        xmin, xmax = min(xmin, point.x), max(xmax, point.x)
        ymin, ymax = min(ymin, point.y), max(ymax, point.y)
    return ((xmin-margin).quantize(_GRID, rounding=ROUND_FLOOR),
            (ymin-margin).quantize(_GRID, rounding=ROUND_FLOOR),
            (xmax+margin).quantize(_GRID, rounding=ROUND_CEILING),
            (ymax+margin).quantize(_GRID, rounding=ROUND_CEILING))


def _graphic_rows(items, check):
    result = []
    for layer, value, vertices in items:
        check()
        flag = ('t' if value else 'nil') if isinstance(value, bool) else _number(value)
        row = [_string(layer), flag]
        points = []
        for vertex in vertices:
            check()
            point = _point(vertex)
            if not points or points[-1] != point:
                points.append(point)
        is_shape = isinstance(value, bool)
        if is_shape and points and points[0] == points[-1]:
            points.pop()
        if len(set(points)) < (3 if is_shape else 2):
            raise DownloadError('Allegro 图元尺寸低于输出精度')
        result.append(_form(*row, *points))
    return result


def _put_padstack(stacks, name, definition):
    if stacks.setdefault(name, definition) != definition:
        raise DownloadError('Allegro 焊盘栈名称哈希冲突：' + name)


def _package_data(component, options, model_assets, check):
    check()
    footprint = ALLEGRO.require(component, 'footprint')
    entries = []

    def append_entry(source_id, code, message, **details):
        entry = _entry(component.part, source_id, code, message, **details)
        entries.append(entry)
        if entry['severity'] == 'warning':
            log_event('WARNING', 'export.cadence_allegro_warning', part=safe_part(component.part), code=code)

    numbers = iter(allegro_pin_numbers(footprint, check=check))
    place_points, shapes, lines, texts, pins = [], [], [], [], []
    stacks = {}
    for item in footprint.items:
        check()
        if isinstance(item, Graphic):
            _add_graphic(item, append_entry, shapes, lines, texts, place_points, check)
            continue
        if isinstance(item, Via):
            # TargetCapabilities already validated the through-via span and sizes.
            pad = Pad(shape='ellipse', center=item.center, copper_center=item.center,
                      size=Point(item.diameter, item.diameter), layer='all_copper', drill=item.drill)
            assigned = ''
        else:
            pad = item
            original, assigned = next(numbers)
            if assigned and assigned != original:
                message = _duplicate_message(original, assigned)
                append_entry(pad.source_id, 'allegro_duplicate_pad_renamed', message,
                             original=original, assigned=assigned)
                _LOG.warning('allegro_duplicate_pad_renamed %s %s', safe_part(component.part), message)
        name, definition, (number, stack, center, rotation) = _add_pad(
            pad, assigned, append_entry, shapes, place_points, check)
        _put_padstack(stacks, name, definition)
        pins.append(_form(_string(number) if number else 'nil', _string(stack),
                          _number(center.x), _number(center.y), _number(rotation)))

    for layer in ('REF DES/SILKSCREEN_TOP', 'REF DES/ASSEMBLY_TOP'):
        texts.append((layer, 'REF*', Point(), _ZERO, '1', 'center', False))
    text_rows = []
    for layer, text, pos, rotation, block, justify, mirrored in texts:
        check()
        text_rows.append(_form(_string(layer), _string(text), _number(pos.x), _number(pos.y),
                               _number(rotation), _string(block), _string(justify), 't' if mirrored else 'nil'))
    stack_rows = []
    for name, definition in sorted(stacks.items()):
        check()
        stack_rows.append(_form(_string(name), *definition))
    geometry = (('padstacks', stack_rows), ('pins', pins), ('shapes', _graphic_rows(shapes, check)),
                ('lines', _graphic_rows(lines, check)), ('texts', text_rows))
    step, step_files, height = _model_data(component, options, model_assets, append_entry, place_points, check)
    bound = _bbox(place_points, options.place_bound_margin, check)
    if bound[0] >= bound[2] or bound[1] >= bound[3]:
        raise DownloadError('Allegro 封装占位区尺寸无效')
    drawing_points = [Point(*bound[:2]), Point(*bound[2:]), Point()]
    for _, _, vertices in [*shapes, *lines]:
        check()
        drawing_points.extend(vertices)
    for _, _, pos, *_ in texts:
        check()
        drawing_points.append(pos)
    # Reserve working space for the editor beyond every emitted graphic.
    extents = _bbox(drawing_points, D('10'), check)
    place_bound = (*map(_number, bound), height.get('max_mm', 'nil'), height.get('min_mm', 'nil'))
    rows = (('units', ('"millimeters"', '4')), ('extents', tuple(map(_number, extents))), *geometry,
            ('place_bound', place_bound), ('step', step))
    summary = dict(part=component.part, padstacks=sorted(stacks),
                   step=step_files[0][0] if step_files else None, height=height)
    return rows, step_files, summary, entries, stacks


def _render(name, part, rows, check):
    part = _ascii(part).replace('\r', ' ').replace('\n', ' ')
    header = f'; LCSC3D Allegro format {FORMAT_VERSION} runtime {RUNTIME_VERSION} part {part}'
    data = [header, f"(lcsc3dBuildPackage '(lcsc3d_package {FORMAT_VERSION} {_string(name)}"]
    for key, values in rows:
        check()
        if key in ('padstacks', 'pins', 'shapes', 'lines', 'texts') and values:
            data.append(f'  ({key}')
            for value in values:
                check()
                data.append('    ' + value)
            data.append('  )')
        else:
            data.append('  ' + _form(key, *values))
    data.append('))\n')
    # The Allegro command replay idiom is also used by MIT jlc2cadence (ccf-ref).
    script = f'skill load("{RUNTIME_FILE}")\nskill load("{name}.il")\nexit\n'
    return '\n'.join(data).encode('ascii'), script.encode('ascii')


@traced('export.cadence_allegro_package', lambda component, **kw: {
    'part': safe_part(component.part), 'format': 'ALLEGRO_PACKAGE', 'stage': 'convert'}, level='INFO')
def build_package(component, *, options=AllegroOptions(), model_assets=None, check=lambda: None):
    """Build one package and its report, with optional STEP payloads keyed by SHA-256."""
    rows, step_files, summary, entries, _ = _package_data(component, options, model_assets, check)
    name = package_name(component.footprint.name)
    data, script = _render(name, component.part, rows, check)
    report = _report(runtime_source(), options)
    report['packages'].append(dict(summary, package=name))
    report['entries'].extend(entries)
    return AllegroPackage(name, data, script, step_files, report)


@traced('export.cadence_allegro_library', lambda components, **kw: {
    'format': 'ALLEGRO_PACKAGE', 'stage': 'convert'}, level='INFO')
def build_library(components, *, options=AllegroOptions(), model_assets=None, check=lambda: None):
    """Return (relative-path-to-bytes mapping, report), with one runtime per library.

    Share packages with identical emitted footprint geometry under the same
    name. The first part in lexical order supplies the drawing and model.
    Reserve natural package names before assigning numeric collision suffixes.
    """
    runtime = runtime_source()
    artifacts = {'allegro/' + RUNTIME_FILE: runtime}
    report = _report(runtime, options)
    pending = []
    padstacks = {}
    for component in components:
        check()
        rows, files, summary, entries, stacks = _package_data(component, options, model_assets, check)
        for name, definition in stacks.items():
            check()
            _put_padstack(padstacks, name, definition)
        base = package_name(component.footprint.name)
        geometry = tuple(tuple(values) for key, values in rows
                         if key in ('padstacks', 'pins', 'shapes', 'lines', 'texts'))
        pending.append((base, geometry, rows, files, summary, entries))
    reserved = {record[0] for record in pending}
    known = {}
    used = set()
    for base, geometry, rows, files, summary, entries in sorted(pending, key=lambda record: (
            record[0], record[4]['part'], record[1], record[2][-2:])):
        check()
        report['entries'].extend(entries)
        existing = known.get((base, geometry))
        if existing is not None:
            owner, owner_pose = existing
            report['packages'].append(dict(owner, part=summary['part']))
            report['entries'].append(_entry(
                summary['part'], '', 'allegro_package_reused', '相同封装几何共用一个 Allegro 封装',
                severity='info', package=owner['package'], shared_from=owner['part']))
            if owner_pose != rows[-2:]:
                report['entries'].append(_entry(
                    summary['part'], '', 'allegro_shared_package_model_differs',
                    '共用封装的模型关联或占位高度不同，采用首个元件的数据',
                    package=owner['package'], shared_from=owner['part']))
                log_event('WARNING', 'export.cadence_allegro_warning',
                          part=safe_part(summary['part']), code='allegro_shared_package_model_differs')
            continue
        name, suffix = base, 2
        while name in used:
            check()
            tail = f'_{suffix}'
            name = base[:31-len(tail)] + tail
            while name in reserved:
                check()
                suffix += 1
                tail = f'_{suffix}'
                name = base[:31-len(tail)] + tail
            suffix += 1
        used.add(name)
        summary = dict(summary, package=name)
        known[(base, geometry)] = (summary, rows[-2:])
        report['packages'].append(summary)
        data, script = _render(name, summary['part'], rows, check)
        artifacts[f'allegro/{name}.il'] = data
        artifacts[f'allegro/{name}.scr'] = script
        artifacts.update(files)
    return artifacts, report
