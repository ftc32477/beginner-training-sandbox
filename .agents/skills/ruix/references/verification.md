# Ruix 验收规范

`scripts/ruix.py verify` 生成机器可读的报告（JSON），并给出 `pass` / `review` / `fail` 三档结论。

## 1. 指标定义

| 字段 | 含义 | 计算方式 |
|---|---|---|
| `text.pdf_chars` / `text.docx_chars` | 归一化字符数 | NFKC、去多余空白、统一大小写 |
| `text.similarity` | 文本相似度 | `SequenceMatcher` 比值 |
| `text.recall` | PDF 文本被保留的比例 | 匹配字符数 / PDF 字符数 |
| `text.precision` | DOCX 文本对应原 PDF 的比例 | 匹配字符数 / DOCX 字符数 |
| `pages.pdf` / `pages.docx` | 页数 | DOCX 未渲染时为 `null` |
| `geometry.page_sizes` | 每页尺寸（pt）与方向 | 与 DOCX Section 对比，容差 3pt |
| `geometry.margins` | 估算 PDF 文本边距 vs DOCX 节边距 | 仅作提示，不作为硬失败 |
| `objects.tables` | PDF / DOCX 表格数 | PDF 使用 `page.find_tables()`，失败则 `null` |
| `objects.images` | PDF / DOCX 图片数 | 分别统计页面图片与 DOCX 图片部件 |
| `fonts` | PDF 字体、DOCX 字体、未映射字体 | 去子集前缀后比对 |
| `visual.pages_compared` | 已渲染对比的页数 | DOCX 回渲 PDF 后逐页比较 |
| `visual.mae` | 平均像素误差（0–255） | 灰度/缩放对齐后的平均绝对差 |
| `visual.blank_pages` | 空白页页码 | 渲染后像素方差过低 |
| `warnings` | 降级、缺依赖、无法判定项 | 必须逐条解释 |

## 2. 判定阈值

### `pass`

同时满足：

- `recall ≥ 0.97` 且 `similarity ≥ 0.98`；
- `precision ≥ 0.95`；
- 页面尺寸/方向全部匹配（允许 3pt）；
- 若 PDF 有可检测表格：`tables.docx == tables.pdf`；
- 若 PDF 含图片：`images.docx >= images.pdf`（允许拆分/合并 1 处以内时记 warning）；
- 若已视觉对比：`visual.mae ≤ 12` 且 `blank_pages` 不包含源 PDF 的非空白页；
- 无 `fail` 级别的 warning。

### `review`

满足任一：

- `recall ≥ 0.90` 但未达到 pass；
- 页数差 ≤ 1 页或尺寸误差在 3–10pt；
- 表格/图片数量不一致但在合理误差内；
- 未完成视觉对比（`visual_checked: false`）；
- 公式、多栏、跨页表格等复杂结构存在，需人工复核。

### `fail`

满足任一：

- `recall < 0.90` 或 DOCX 文本为空而 PDF 有文本；
- 页数差 > max(1, 10%)；
- 大面积空白页/内容溢出；
- 加密/损坏/无法打开；
- 关键内容（表格主体、图片、章节）明显丢失。

## 3. 人工复核清单

自动指标通过后，仍需对以下高风险项做视觉抽查（至少封面、目录、正文首页、表格页、图片页、末页）：

- [ ] 页面尺寸、方向、页边距与 PDF 一致
- [ ] 标题层级、字号、加粗/斜体、颜色一致
- [ ] 段落缩进、行距、对齐方式一致
- [ ] 中文字体无方块/回退，英文/数字字体接近
- [ ] 表格列宽、边框、合并单元格、跨页表头正确
- [ ] 图片比例、位置、清晰度正常
- [ ] 页眉、页脚、页码、分节正确
- [ ] 多栏阅读顺序正确，无左右栏交错
- [ ] 列表符号/编号层级正确
- [ ] 公式、上标下标、特殊符号未乱码
- [ ] 文档可编辑：文字不是图片/文本框堆叠，表格不是截图
- [ ] 未覆盖原 PDF，输出文件位置正确

## 4. 报告使用方式

- 交付前先看 `status` 和 `reasons`；
- `warnings` 中每条都要在交付说明中回应；
- 若 `visual_checked=false`，必须写明“仅完成文本与结构检查，未完成视觉检查”；
- 修复后重新生成报告，不沿用旧报告。
