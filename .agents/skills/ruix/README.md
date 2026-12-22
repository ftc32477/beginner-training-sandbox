# Ruix

Ruix 是一个面向 Agent 的 PDF → Word 排版还原技能包。它把转换拆成四个可验证阶段：**分析 → 转换 → 验收 → 修复复验**，目标是避免“文字导出来了，但排版全乱”的假成功。

## 目录结构

```text
ruix/
├── SKILL.md                      # 技能入口与工作流（Agent 自动加载）
├── README.md                     # 本说明
├── references/
│   ├── layout-rules.md           # 版式映射规则与易错点
│   ├── verification.md           # 验收指标、阈值与人工清单
│   └── troubleshooting.md        # 常见故障与修复决策树
├── scripts/
│   ├── ruix.py                   # CLI：doctor/analyze/convert/verify/run
│   ├── analyzer.py               # PDF 结构与风险分析
│   ├── converter.py              # pdf2docx 转换、OCR 衔接与 DOCX 后处理
│   ├── verifier.py               # 文本/结构/视觉验收
│   ├── requirements.txt          # Python 依赖
│   └── setup_env.sh              # 创建技能内虚拟环境并安装依赖
└── tests/
    └── test_ruix.py              # 离线单元测试与 CLI 冒烟测试
```

## 快速开始

```bash
# 1. 可选：在技能目录创建隔离虚拟环境（需要网络）
bash scripts/setup_env.sh
PY=.venv/bin/python

# 2. 检查环境
$PY scripts/ruix.py doctor

# 3. 一键运行：分析 → 转换 → 验收
$PY scripts/ruix.py run input.pdf -o output.docx --report verify.json

# 或分步执行
$PY scripts/ruix.py analyze input.pdf -o analysis.json
$PY scripts/ruix.py convert input.pdf -o output.docx
$PY scripts/ruix.py verify input.pdf output.docx -o verify.json --render
```

不创建虚拟环境时，把 `$PY` 换成 `python3`，并确保已安装 `requirements.txt` 中的依赖。

## 依赖与外部工具

- **Python 3.10+**
- 必需 Python 包：`pdf2docx`（自动带入 `PyMuPDF`、`python-docx`、`numpy`、`opencv-python-headless` 等）、`Pillow`
- 推荐外部工具：
  - `ocrmypdf`：扫描版 PDF 的 OCR 预处理（也可先手工 OCR）
  - `libreoffice` / `soffice`：把 DOCX 回渲为 PDF，用于视觉对比
  - `pdftotext`、`pdfinfo`：无 PyMuPDF 时的降级分析（Poppler）

## 验收口径

`verify` 默认按以下规则给出 `pass` / `review` / `fail`：

- 文本召回率 ≥ 0.97、文本相似度 ≥ 0.98；
- 页数与页面尺寸/方向一致（允许 3pt 误差）；
- 表格数、图片数与源 PDF 一致；
- 若完成渲染对比：平均像素误差不超过阈值，且无整页空白/错位；
- 未完成渲染时，报告明确标记 `visual_checked: false`，状态最高只能为 `review`。

详细阈值和报告字段见 `references/verification.md`。

## 设计约束

- 仅本地处理文件，不联网上传文档。
- 不覆盖输入 PDF；默认输出到用户指定或 `.docx` 新文件。
- 不执行 PDF 内嵌 JavaScript、不启用宏；加密 PDF 只使用用户提供的密码。
- 单个阶段有超时限制，避免异常文件卡死。
- 所有子命令支持 `--help`，错误信息直接给出下一步操作建议。

## 已知限制

- `pdf2docx` 对复杂多栏、跨页表格、数学公式、矢量图形和艺术字仍可能失真，需要人工复核或重建。
- 没有 LibreOffice 时无法做真实视觉对比；此时只能验证文本和结构指标。
- OCR 质量直接决定扫描件转换质量；低质量扫描件应先纠偏/去噪/提高分辨率。
