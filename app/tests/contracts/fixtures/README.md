# 离线契约测试夹具

- 2026-11-30 00:32 UTC+8 匿名 GET 录制，器件为 C2040 和 C20197。原始录制位于本地忽略目录 `work/contract-recordings/`。
- CAD/SVG 来自 `https://{lceda.cn|easyeda.com}/api/products/{part}/{components|svgs}`。保留真实 JSON 外壳及解析相关字段，封装形状仅留 outline3D。SVG 内容截断为原始根元素的起始标签及闭合标签。
- 3D 库来自 `https://{lceda.cn|easyeda.com}/api/components/{uuid}`。误用文件 UUID 的 HTTP 200 录制保留 `success: false`、`code: 404`、`message`，原始正文没有 `result`。
- STEP 和 OBJ 分别来自 `https://modules.{lceda.cn|easyeda.com}/qAxj6KHrDKw4blvCG8QJPs7Y/{uuid}` 和 `https://modules.{lceda.cn|easyeda.com}/3dmodel/{uuid}`。均截断自真实录制。STEP 保留 HEADER、DATA 边界和文件结束行，OBJ 保留开头九行和首个面。误用库 UUID 的 XML 只保留 Code/Message，关联响应头记录国内 HTTP 403、国际 HTTP 404。双 HTTP 404 和 OBJ 的 HTTP 200 HTML 由测试构造。
- 商品页来自 `https://item.szlcsc.com/{productId}.html`，保留 `__NEXT_DATA__` 中解析所需的商品字段、前两项参数和数据手册字段。夹具按字段白名单裁剪，移除了账号相关字段和跟踪标识。
