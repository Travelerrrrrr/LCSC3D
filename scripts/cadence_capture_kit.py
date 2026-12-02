"""Build an offline OrCAD Capture verification kit or compare a round-trip export."""
import argparse
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
FIXTURES = ROOT / 'app/tests/fixtures'

PART_CASES = (
    'C23922', 'C5209', 'C5423', 'C71035', 'C20916', 'C2040', 'C98976', 'C94598',
    'C2765186', 'C2765186_utf8', 'C456012', 'C163691', 'C8734',
)
POINTS = ('hotpt', 'start')
PIN_FIELDS = ('name', 'type', 'visible')


IMPORT_TCL = r'''# Source this file in the Capture Command Window.
proc lcsc3d_capture_import {root cases} {
    set results [file join $root results]
    if {![catch {file lstat $results existing}]} {
        error "results already exists. Move it aside or use a fresh scratch kit folder."
    }
    file mkdir $results
    set originalDir [pwd]
    set summary [open [file join $results summary.txt] {WRONLY CREAT EXCL}]
    fconfigure $summary -encoding utf-8
    set code [catch {
        # Contain default paths when a Capture version accepts only two arguments.
        cd $results
        foreach case $cases {
            set xml [file join $results ${case}.xml]
            file copy -- [file join $root cases ${case}.xml] $xml
            set olb [file join $results ${case}.olb]
            set log [file join $results ${case}.import.log]
            set tcl [file join $results ${case}.import.tcl]
            set status fail
            set attempts {}
            foreach extra [list [list false $log $tcl true] [list false $log $tcl] {}] {
                # An earlier failed attempt may have left a partial OLB.
                file delete -- $olb
                set argc [expr {2 + [llength $extra]}]
                if {[catch {eval [linsert $extra 0 XMATIC_XML2OLB $xml $olb]} message]} {
                    lappend attempts "$argc arguments: $message"
                } elseif {[file isfile $olb] && [file size $olb] > 0} {
                    set status ok
                    lappend attempts "$argc arguments: ok"
                    break
                } else {
                    lappend attempts "$argc arguments: no nonempty OLB created ($message)"
                }
            }

            set exists [file exists $olb]
            set size [expr {$exists ? [file size $olb] : 0}]
            set errorText ""
            if {$status eq "fail"} {
                set errorText [string map [list "\r" "\\r" "\n" "\\n" "\t" "\\t"] [join $attempts " | "]]
            }
            puts $summary [join [list $case $status $errorText $exists $size] "\t"]
            flush $summary

            set logLines $attempts
            if {![llength [info commands XMATIC_OLB2XML]]} {
                lappend logLines "XMATIC_OLB2XML: not available"
            } elseif {$status eq "ok"} {
                set xml [file join $results ${case}.export.xml]
                if {[catch {XMATIC_OLB2XML $olb $xml} message]} {
                    lappend logLines "XMATIC_OLB2XML: $message"
                } elseif {![file isfile $xml] || [file size $xml] == 0} {
                    lappend logLines "XMATIC_OLB2XML: no nonempty XML created ($message)"
                } else {
                    lappend logLines "XMATIC_OLB2XML: ok"
                }
            }
            set channel [open $log a]
            puts $channel [join $logLines "\n"]
            close $channel
        }
    } message]
    if {$code} {
        set errorInfo $::errorInfo
        set errorCode $::errorCode
    }
    cd $originalDir
    close $summary
    if {$code} {
        error $message $errorInfo $errorCode
    }
    puts "Capture results: $results"
}
lcsc3d_capture_import [file dirname [file normalize [info script]]] {__CASES__}
'''


CHECKLIST = r'''# Cadence Capture 实机验证

请使用 Windows 上的临时文件夹和临时工程。请勿更改 Cadence 许可证、账户设置、Capture 设置、
CIS 配置或用户库。将验证包完整解压到临时文件夹，在 Capture 中打开 **Window > Command Window**，
执行 `source {C:/路径/capture_import.tcl}`（替换为实际路径，保留花括号）。脚本会创建
`results/`。如需重跑，先移走原 `results/`，或使用新的临时文件夹。
`results/summary.txt` 每行依次记录用例名、ok/fail、错误、OLB 是否存在和字节数，
各列以制表符分隔。`manifest.json` 记录输入、预期引脚及转换报告。坐标单位为 10 mil。

1. 导入所有用例，确认每个用例生成非空 OLB，并在 Part Editor 中打开每个器件和单元。
   核对 C23922（双单元及电源脚）、C5209（DIP 双单元及电源脚）、C5423（双单元及文字）、
   C71035（四单元）、C20916（三单元、324 个 BGA 引脚）、C2040、C98976、C94598、
   C2765186、C2765186_utf8、C456012、C163691、C8734（48 引脚）、edge 和 all。
   对 all 核对库中器件数量以及名称是否唯一，记录导入失败、缺失单元或打不开的器件。
2. 在 Part Editor 打开 C23922 和 edge，逐项用 Pin Properties 核对 `manifest.json` 中的
   引脚类型。预期编码依次为 0 Input、1 Bidirectional、2 Output、3 Open Collector、
   4 Passive、5 3-State、6 Open Emitter、7 Power。编码表来自 Capture 17.2 的导出样本，
   须实机确认。若类型发生错位，请记录用例、单元、引脚编号、预期编码和实测类型，并截图。
3. 在临时原理图放置 C23922 的 A、B 单元和 C5209 的两个单元。在默认 0.1 in 网格上
   给每个引脚的外端接线。引脚应能吸附并建立连接，记录不能吸附或连错的引脚。
4. 检查 C2040 的 10 个折线接合点、C98976 的延长和折线、C94598 的延长。核对转换报告中的
   引脚编号，检查图形是否连续并给每个受影响的引脚接线，记录外观异常或连接失败。
5. 检查 C2765186、C456012 的叠放引脚。C456012 的 7 号焊盘应有 3 个叠放副本。
   每组应能用一根线连接全部副本。执行 DRC/ERC，记录有关叠放或重叠引脚的任何警告。
   从 **Tools > Create Netlist > PCB Editor** 生成网表，确认 C2765186 的 13 和 13_2
   属于同一个网络，保存相关网表片段。
6. 检查 edge 的隐藏及可见电源引脚。2 号引脚 P2 应为隐藏的 Power，并隐式接入全局网络 P2。
   可见电源脚应为 Power，所有非电源脚应为可见。检查 C2040 的 IOVDD、DVDD 均为 Power，
   C2765186（含 utf8）及 C456012 的 VBUS、GND 保留同名 Power，EH 及叠放副本依次命名
   为 EH、EH_2、EH_3、EH_4。C23922 的重复 VDD、VSS 电源名应保留。
   使用 Allegro netlister 生成网表，确认无 ORCAP-36047 和 ORCAP-36041 错误，并保存 P2
   全局网络及以上引脚的网表片段。
7. 检查 C2765186 属性值的 ASCII 转换效果，以及 C2765186_utf8 的中文属性值是否正常显示。
   两个用例的 `Library Licence` 都应完整显示中英文原文。记录乱码、缺字或截断位置并截图。
8. 核对各器件的 `PCB Footprint` 属性是否等于 manifest 中 `pcbFootprint` 的 Allegro 名称，
   记录空值或差异。
9. 检查 C5423、C163691 和 edge 的文字、曲线及其他图形。文字位置近似可接受，请记录偏移量
   和方向，并截图标记图形或文字异常。
10. 如果 Tcl 没有导出 XML，用 **File > Export > Library XML** 将 OLB 手动导出到
    `results/<用例>.export.xml`。将仓库的 `scripts/cadence_capture_kit.py` 随验证包一起带到
    临时文件夹，使用 Python 3.10 或更新版本在该文件夹运行比较命令，例如：

    ```powershell
    py -3 -X utf8 .\cadence_capture_kit.py compare .\manifest.json C23922 .\results\C23922.export.xml
    ```

    每个用例都应比较。输出中的整单元统一平移允许通过，请记录平移量及任何差异，并把比较输出保存在
    `results/`。
11. 在 **Help > About** 记录 Capture 的完整版本与构建号，注明是 17.2、17.4 还是 OrCAD X。
    将版本、逐项实测结果、差异和 DRC/ERC 记录放入 `results/`，把整个 `results/` 和截图一起
    压缩成 ZIP 传回，库和报告只使用本次临时工程产生的文件。
'''


def definition(node, path):
    result = node.find(path)
    if result is None:
        raise ValueError(f'{node.tag} is missing {path}')
    return result.attrib


def read_library(root):
    """Read the fields used for verification, ignoring optional Capture XML data."""
    if root.tag != 'Lib':
        raise ValueError(f'Expected a Capture Lib element, received {root.tag}')
    packages = []
    for package in root.findall('Package'):
        attrs = definition(package, 'Defn')
        units, pins = [], []
        for unit in package.findall('LibPart'):
            cell = definition(unit, 'Defn')['CellName']
            units.append(cell)
            numbers = {}
            for node in unit.findall('PhysicalPart/PinNumber/Defn'):
                pin = node.attrib
                position, number = int(pin['position']), pin['number']
                if position in numbers:
                    raise ValueError(f'{cell} has duplicate PinNumber position {position}')
                numbers[position] = number
            for node in unit.findall('NormalView/SymbolPinScalar/Defn'):
                pin = node.attrib
                position = int(pin['position'])
                if position not in numbers:
                    raise ValueError(f'{cell} has no PinNumber for position {position}')
                pins.append(dict(unit=cell, number=numbers.pop(position), name=pin['name'],
                                 type=int(pin['type']), visible=int(pin['visible']),
                                 hotpt=[int(pin['hotptX']), int(pin['hotptY'])],
                                 start=[int(pin['startX']), int(pin['startY'])]))
            if numbers:
                raise ValueError(f'{cell} has PinNumber entries without symbol pins: {list(numbers.values())}')
        packages.append(dict(name=attrs['name'], pcbFootprint=attrs.get('pcbFootprint', ''),
                             refdesPrefix=attrs.get('refdesPrefix', ''), units=units, pins=pins))
    return packages


def _build(outdir):
    from lcsc3d.core.errors import DownloadError
    from lcsc3d.eda.cadence_capture import build_capture_library, validate_capture_xml
    from lcsc3d.eda.eda_ir import loads
    from lcsc3d.eda.easyeda_import import parse_component

    with gzip.open(FIXTURES / 'official_ad_cases.json.gz', 'rt', encoding='utf-8') as stream:
        data = {case['part']: case['data'] for case in json.load(stream)['cases']}
    for fixture in sorted(FIXTURES.glob('C*.json')):
        if fixture.stem[1:].isdigit():
            data[fixture.stem] = json.loads(fixture.read_text('utf-8'))
    parts = {part: parse_component(data[part], part) for part in sorted(data)}
    edge = loads((FIXTURES / 'cadence_capture_edge.json').read_text('utf-8'))
    cases = {name: [parts[name.removesuffix('_utf8')]] for name in PART_CASES}
    cases.update(edge=[edge], all=[*parts.values(), edge])

    outdir = Path(outdir)
    (outdir / 'cases').mkdir(parents=True, exist_ok=True)
    manifest = {'cases': {}}
    for name, components in cases.items():
        ascii_safe = name != 'C2765186_utf8'
        library = f'LCSC3D_{name}'
        payload, errors, report = build_capture_library(components, library, ascii_safe=ascii_safe)
        if errors or payload is None:
            raise ValueError(f'Could not build {name}: {errors}')
        try:
            validate_capture_xml(payload)
        except DownloadError as exc:
            raise ValueError(f'Invalid XML for {name}: {exc}') from exc
        xml = f'cases/{name}.xml'
        (outdir / xml).write_bytes(payload)
        packages = read_library(ET.fromstring(payload))
        manifest['cases'][name] = dict(xml=xml, sha256=sha256(payload).hexdigest(), library=library,
                                      ascii_safe=ascii_safe, packages=packages, report=report)

    (outdir / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', 'utf-8', newline='\n')
    (outdir / 'capture_import.tcl').write_text(IMPORT_TCL.replace('__CASES__', ' '.join(cases)), 'utf-8', newline='\n')
    (outdir / 'CHECKLIST.md').write_text(CHECKLIST, 'utf-8', newline='\n')
    print(f'Built {len(cases)} Capture cases in {outdir}')


def build(outdir):
    if os.environ.get('LOCALAPPDATA'):
        _build(outdir)
        return

    from lcsc3d.core.app_logging import close_logging

    previous = os.environ.get('LOCALAPPDATA')
    with tempfile.TemporaryDirectory(prefix='lcsc3d-capture-') as localappdata:
        os.environ['LOCALAPPDATA'] = localappdata
        try:
            _build(outdir)
        finally:
            close_logging()
            if previous is None:
                del os.environ['LOCALAPPDATA']
            else:
                os.environ['LOCALAPPDATA'] = previous


def _unique_index(items, key, label):
    index = {}
    for item in items:
        value = key(item)
        if value in index:
            raise ValueError(f'Duplicate {label}: {value}')
        index[value] = item
    return index


def _pins_by_unit(package):
    units = _unique_index(package['units'], str.casefold, f"unit in {package['name']}")
    grouped = {cell: [] for cell in units}
    for pin in package['pins']:
        grouped[pin['unit'].casefold()].append(pin)
    return {cell: _unique_index(pins, lambda p: p['number'], f'pin number in {units[cell]}')
            for cell, pins in grouped.items()}


def _compare_unit(location, expected, actual, differences):
    expected_numbers, actual_numbers = set(expected), set(actual)
    for number in sorted(expected_numbers - actual_numbers):
        differences.append((f'{location}/{number}', 'pin number', 'present', 'missing'))
    for number in sorted(actual_numbers - expected_numbers):
        differences.append((f'{location}/{number}', 'pin number', 'missing', 'present'))

    numbers = sorted(expected_numbers & actual_numbers)
    offsets = {tuple(new - old for old, new in zip(expected[number][point], actual[number][point], strict=True))
               for number in numbers for point in POINTS}
    fields = PIN_FIELDS
    if len(offsets) > 1:
        fields += POINTS
    elif offsets and offsets != {(0, 0)}:
        (dx, dy), = offsets
        print(f'{location}: uniform translation dx={dx}, dy={dy} (10 mil units)')

    for number in numbers:
        for field in fields:
            before, after = expected[number][field], actual[number][field]
            if before != after:
                differences.append((f'{location}/{number}', field, before, after))


def _check_pin_rules(package, differences):
    """Check whole-package pin rules independently of the reference manifest."""
    power_names = {pin['name'].casefold() for pin in package['pins'] if pin['type'] == 7}
    seen = set(power_names)
    for pin in package['pins']:
        if pin['type'] == 7:
            continue
        location = f"{package['name']}/{pin['unit']}/{pin['number']}"
        if pin['visible'] == 0:
            differences.append((location, 'invisible non-power pin', 'visible', 'hidden'))
        name = pin['name'].casefold()
        if name in seen:
            differences.append((location, 'duplicate non-power name', 'unique', pin['name']))
        seen.add(name)


def compare(manifest, case, exported_xml):
    manifest = json.loads(Path(manifest).read_text('utf-8'))
    case_data = manifest['cases'][case]
    expected = _unique_index(case_data['packages'], lambda p: p['name'].casefold(), 'manifest package')
    actual = _unique_index(read_library(ET.parse(exported_xml).getroot()), lambda p: p['name'].casefold(),
                           'exported package')
    differences = []
    for package in actual.values():
        _check_pin_rules(package, differences)
    for name in sorted(expected.keys() | actual.keys()):
        if name not in expected:
            differences.append((actual[name]['name'], 'package', 'missing', 'present'))
            continue
        if name not in actual:
            differences.append((expected[name]['name'], 'package', 'present', 'missing'))
            continue

        before, after = expected[name], actual[name]
        location = before['name']
        if before['pcbFootprint'] != after['pcbFootprint']:
            differences.append((location, 'pcbFootprint', before['pcbFootprint'], after['pcbFootprint']))
        before_units, after_units = _pins_by_unit(before), _pins_by_unit(after)
        if len(before_units) != len(after_units):
            differences.append((location, 'unit count', len(before_units), len(after_units)))

        paired = [(cell, cell) for cell in before_units if cell in after_units]
        # Capture may rename cell suffixes. Pair the remaining cells in library order.
        paired.extend(zip((cell for cell in before_units if cell not in after_units),
                          (cell for cell in after_units if cell not in before_units)))
        labels = {cell.casefold(): cell for cell in before['units']}
        for old_cell, new_cell in paired:
            _compare_unit(f'{location}/{labels[old_cell]}', before_units[old_cell], after_units[new_cell], differences)

    if not differences:
        print(f'{case}: no differences ({len(expected)} packages)')
        return 0

    print(f'{case}: {len(differences)} differences')
    rows = [('Package/unit/pin', 'Field', 'Expected', 'Exported'), *differences]
    rows = [tuple(map(str, row)) for row in rows]
    widths = [max(map(len, column)) for column in zip(*rows)]
    for row in rows:
        print(' | '.join(value.ljust(width) for value, width in zip(row[:-1], widths)) + ' | ' + row[-1])
    return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    build_command = commands.add_parser('build', help='write a kit to a scratch directory')
    build_command.add_argument('outdir', type=Path)
    compare_command = commands.add_parser('compare', help='compare a Capture export with the manifest')
    compare_command.add_argument('manifest', type=Path)
    compare_command.add_argument('case')
    compare_command.add_argument('exported_xml', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'compare':
            return compare(args.manifest, args.case, args.exported_xml)
        build(args.outdir)
    except (OSError, ValueError, KeyError, ET.ParseError) as exc:
        print(f'Capture kit: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
