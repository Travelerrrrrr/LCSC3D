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

默认跟随来源电气类型，也可按 KiCad 的策略选项统一覆盖。

| IR 类型 | Capture 类型及编码 |
| --- | --- |
| input | Input (0) |
| bidirectional | Bidirectional (1) |
| output | Output (2) |
| open_collector | Open Collector (3) |
| passive、unspecified | Passive (4) |
| tri_state | 3-State (5) |
| open_emitter | Open Emitter (6) |
| power、power_in（可见） | Power (7) |
| power、power_in（隐藏） | Passive (4)，报警 |
| power_out | Power (7)，报警 |
| free、no_connect、其他未知类型 | Passive (4)，报警 |

Capture 隐藏电源引脚会按引脚名自动连接全局网络，隐藏的 power 和 power_in 按无源引脚导出以避免这一行为。power_out 缺少独立的目标类型，按通用 Power 导出。引脚须为非零水平或垂直线段，编号在整个 Package 内非空且唯一。

## 名称、封装和属性

- Package 名称由符号名称生成，缺省使用供应商编号。保留 ASCII 字母、数字、下划线、点和连字符，替换其他字符、合并下划线；超过 31 字符时取前 24 字符及下划线加 SHA-1 前 6 位。库内名称不区分大小写，冲突时追加供应商编号及序号，保持 31 字符限制。
- PCB Footprint 必须与 Allegro 封装的 PSM 文件基名一致。默认使用共享的 `cadence_common.allegro_footprint_name` 生成小写名称，保留字母、数字、下划线、连字符，且以字母或数字开头，按同样的 31 字符及摘要规则截短。调用方可传入已分配的封装名称。
- 同号电气焊盘共用 `pad_number_aliases` / `pad_pin_names` 规则。第一个保留编号，其他使用 `_2`、`_3` 等后缀，避开已有编号。Capture 在同一位置叠放相同电气属性的引脚副本，PhysicalPart 分别记录唯一编号。无编号焊盘、机械孔和过孔不参与此规则。
- 保留有效的符号属性、说明、来源和供应商编号，重复属性取首项。默认去除含非 ASCII 字符的括号注释及剩余非 ASCII 字符、整理空白。可关闭属性值 ASCII 转换，属性名仍须为 ASCII。属性值最多 32767 个 UTF-16 代码单元，XML 非法字符会被移除。`Library Licence` 使用 UTF-8 输出原始许可，仅移除 XML 非法字符，超过长度限制时报错。中文许可在真实 Capture 中的显示效果仍待验证。

矩形统一直角、无填充，白色或无色填充按透明输出。曲线以 IR 路径展开为线段或闭合多边形。线宽使用 Capture 细线，普通文本的字宽和位置采用估算。

## 转换报告

| 级别 | 代码 | 含义 |
| --- | --- | --- |
| warning | capture_hidden_power_pin | 隐藏电源引脚改为无源 |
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
