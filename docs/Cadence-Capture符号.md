# Cadence Capture 符号库（Beta）

最低支持 OrCAD Capture 17.2。LCSC3D 从 IR 1.5 生成 Library XML，用户在 Capture 中通过 **File > Import > Library XML** 将其导入为 OLB 库，也可以在 Capture 的 Tcl 命令环境中执行：

```tcl
XMATIC_XML2OLB <xml> <olb>
```

LCSC3D 不启动或调用 Cadence。多单元符号按原单元顺序生成异构 Package，CellName 使用 A、B、…、Z、AA、AB 等后缀。

## 坐标与网格

IR 使用 Decimal 毫米及 Y 轴向上坐标。Capture 使用 10 mil（0.254 mm）整数单位，X 向右、Y 向下。坐标与尺寸按 ROUND_HALF_UP 舍入，量化误差超过 0.000001 单位时记录最大误差。

每个符号单元将引脚的电气连接端按以下优先级对齐到 100 mil 网格。

1. 整体平移：优先减少垂直于引脚方向的偏差，再减少沿引脚方向的偏差，并尽量缩小移动量。图形和文字同步平移。
2. 延长引脚：沿引脚方向向外延长至下一条网格线，本体连接端固定。
3. 折线接合：垂直移动引脚至相邻网格线并加线连接原本体端，保持引脚顺序并避让其他引脚连接端。若没有可用位置，则保留坐标并报警。

当前工作树中的 27 个归档样本与 4 个额外独立样本共 31 个器件、39 个单元（原计划统计为 40 个单元）。实际回归结果：

| 对齐方式 | 样本结果 |
| --- | --- |
| 仅需整体平移策略（含已对齐的单元） | 36/39 个单元 |
| C94598 | 延长 1 个引脚 |
| C98976 | 延长 7 个引脚，折线接合 2 个引脚 |
| C2040 | 折线接合 10 个引脚 |

全部原始引脚连接端均位于 100 mil 网格。同单元连接端互不重合，同号焊盘叠放产生的副本除外。

## 引脚电气类型

默认使用 `source` 策略，根据下表转换来源电气类型。`unspecified`、`bidirectional`、`passive` 的引脚名若符合电源规则，按 Power 导出。显式选择 `passive` 等覆盖策略时，使用所选类型，跳过按名称识别。

| IR 类型 | Capture 类型及编码 |
| --- | --- |
| input | Input (0) |
| bidirectional | Bidirectional (1) |
| output | Output (2) |
| open_collector | Open Collector (3) |
| passive、unspecified | Passive (4) |
| tri_state | 3-State (5) |
| open_emitter | Open Emitter (6) |
| power、power_in | Power (7) |
| power_out | Power (7)，报警 |
| free、no_connect、其他未知类型 | Passive (4)，报警 |

识别时先去掉名称两端的空白，再对全名进行不区分大小写的匹配。

| 电源族 | 匹配范围 |
| --- | --- |
| 地 | `GND`、`AGND`、`DGND`、`PGND`、`SGND`、`EGND`、`GNDA`、`GNDD`、`VSS`、`VSSA`、`VSSIO`、`AVSS`、`DVSS`，以及 `GND` 或 `VSS` 后接数字或下划线后缀 |
| 电源 | `VDD` 或 `VCC`，可带 `A`、`D`、`IO`、`P` 前缀及后缀，例如 `VDDA`、`VDDIO`、`VDD_CORE`、`VDDS_DDR`、`VDDSHV6`、`VCC3V3`、`VCCIO`、`IOVDD`、`DVDD`、`AVDD`、`PVDD`、`AVCC`、`DVCC` |
| 其他 | `VBUS`、`VBAT`、`VEE` |

后缀仅允许 ASCII 字母、数字及下划线，且不得包含 `SENSE`、`REF`、`EN`、`DET`、`OK`、`FB`、`PG`。`VIN`、`VOUT`、`VREF*`、`EN`、`SW`、`EH`、`NC`、`N/C`、`USB_VDD` 或含 `#`、`/`、内部空白的名称均不匹配。

## 引脚可见性与重名

| 导出类型及 IR 可见性 | XML 规则 | 报告代码 |
| --- | --- | --- |
| Power，隐藏 | `type="7"`、`visible="0"`，按引脚名隐式连接到同名全局网络 | `capture_hidden_power_pin` |
| Power，可见 | `type="7"`、`visible="1"` | 按名称识别时为 `capture_power_by_name`，`power_out` 转换时为 `capture_power_out` |
| 非 Power，隐藏 | `visible="1"` | `capture_hidden_pin_shown` |
| 非 Power，可见 | `visible="1"` | 未知类型回退为 Passive 时为 `capture_pin_type_fallback` |

同一引脚可以触发多条警告。例如隐藏的未知类型同时记录类型回退和改为可见。
引脚须为非零水平或垂直线段，编号在整个 Package 内非空且唯一。

名称比较不区分大小写，范围覆盖整个 Package 的所有单元和叠放副本，与 Allegro netlister 的 `pstchip` 范围一致。Power 引脚可以同名。对非 Power 引脚，按单元顺序输出，每个原始引脚后紧跟其叠放副本。首个非 Power 名称保留，后续重名或与 Power 重名时，从 `_2` 开始选用最小可用后缀。所有原始名称和已分配的名称均保留占位。空名称在分配前回退为原引脚编号。每个 Package 的重命名汇总在一条 `capture_pin_renamed` 警告中，包含引脚编号、原名及新名。Allegro 封装只输出焊盘编号。

## 名称、封装和属性

- Package 名称由符号名称生成，缺省使用供应商编号。保留 ASCII 字母、数字、下划线、点和连字符，替换其他字符、合并下划线；超过 31 字符时取前 24 字符及下划线加 SHA-1 前 6 位。库内名称不区分大小写，冲突时追加供应商编号及序号，保持 31 字符限制。
- PCB Footprint 必须与 Allegro 封装的 PSM 文件基名一致。默认使用共享的 `cadence_common.allegro_footprint_name` 生成小写名称，保留字母、数字、下划线、连字符，且以字母或数字开头，按同样的 31 字符及摘要规则截短。调用方可传入已分配的封装名称。
- 同号电气焊盘共用 `pad_number_aliases` / `pad_pin_names` 规则。第一个保留编号，其他使用 `_2`、`_3` 等后缀，避开已有编号。Capture 在同一位置叠放相同电气属性的引脚副本，PhysicalPart 分别记录唯一编号。无编号焊盘、机械孔和过孔不参与此规则。
- 保留有效的符号属性、说明、来源和供应商编号，重复属性取首项。默认去除含非 ASCII 字符的括号注释及剩余非 ASCII 字符、整理空白。可关闭属性值 ASCII 转换，属性名仍须为 ASCII。属性值最多 32767 个 UTF-16 代码单元，XML 非法字符会被移除。`Library Licence` 使用 UTF-8 输出原始许可，仅移除 XML 非法字符，超过长度限制时报错。中文许可在真实 Capture 中的显示效果仍待验证。

矩形统一直角、无填充，白色或无色填充按透明输出。曲线以 IR 路径展开为线段或闭合多边形。线宽使用 Capture 细线，普通文本的字宽和位置采用估算。

## 转换报告

| 级别 | 代码 | 含义 |
| --- | --- | --- |
| warning | capture_power_by_name | 按引脚名识别为电源引脚，记录原电气类型 |
| warning | capture_hidden_power_pin | 隐藏电源引脚在 Capture 中会按同名全局网络隐式连接 |
| warning | capture_hidden_pin_shown | 非电源隐藏引脚已改为可见 |
| warning | capture_pin_renamed | 重名的非电源引脚已加后缀 |
| warning | capture_power_out | 电源输出改为通用电源 |
| warning | capture_pin_type_fallback | 未支持电气类型改为无源 |
| warning | capture_quantized | 10 mil 量化误差及最大误差 |
| info | capture_grid_shift | 单元平移量 |
| warning | capture_pin_lengthened | 引脚编号及延长量 |
| warning | capture_pin_jog | 折线接合的引脚编号及偏移 |
| warning | capture_pin_off_grid | 无法对齐的引脚 |
| info | capture_rect_square_corners | 圆角矩形按直角绘制 |
| info | capture_stroke_width | 线宽按细线绘制 |
| warning | capture_text_rotation | 非直角文字 |
| info | capture_text_approx | 文字位置、尺寸估算 |
| warning | capture_pin_label_partial | 同单元的引脚名称统一显示 |
| warning | capture_stacked_pins | 同号焊盘叠放引脚及别名 |
| warning | capture_alias_without_pin | 焊盘别名缺少对应符号引脚 |
| warning | capture_property_skipped | 跳过非 ASCII 属性名 |
| warning | capture_property_ascii | 属性值 ASCII 转换及原值 |
| warning | capture_property_truncated | 属性值超长截断 |

批量转换允许局部失败，应用日志记录器件编号、失败原因类型、阶段以及近似转换的警告代码，完整的转换详情通过报告返回。

## 验证范围

现有自动化测试验证 XML 结构、属性、单元与引脚编号对应关系、包围盒、网格位置、错误隔离及确定性输出。Beta 阶段仍需在真实 Capture 17.2+ 中验证 XML 导入、OLB 保存及重新打开、符号显示与连线（尤其是折线和叠放引脚）、ERC、电源全局网络行为，以及与 Allegro 封装的网表联动。

在 OrCAD Capture 17.4-2019 S039 上复测时，将新 XML 导入 OLB 并放置器件，通过 **Tools > Create Netlist > PCB Editor** 使用 Allegro netlister 生成网表。确认没有 ORCAP-36047（不可见的非电源引脚）或 ORCAP-36041（引脚重名），并核对以下结果。

- edge（C90000001）的 2 号引脚 P2 是隐藏的 Power，引脚通过名称隐式连接到全局网络 P2。核对 `pstchip` 中的引脚类型及网表中的网络归属。
- C2040 的 IOVDD（49、42、33、22、10、1）和 DVDD（50、23）均为 Power，各组保留同名。C23922 的 VDD 和 VSS 同样保留电源重名。
- C2765186 及其 UTF-8 用例的 14、14_2、13、13_2 号引脚分别命名为 `EH`、`EH_2`、`EH_3`、`EH_4`。C456012 的 7、7_2、7_3、7_4 号引脚按相同顺序命名。各组叠放副本应与基准引脚接入同一网络，VBUS 和 GND 保留同名 Power。
- 重新导出 Library XML，并对每个用例运行验证包的 `compare`。比较会报告不可见的非 Power 引脚和 Package 内的非 Power 重名。
