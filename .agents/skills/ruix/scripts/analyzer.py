#!/usr/bin/env python3
"""Ruix PDF 分析器：识别页面、字体、图片、表格、分栏与扫描页等排版风险。"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

SUBSET_RE = re.compile(r"^[A-Z]{6}\+")


class RuixError(RuntimeError):
    """可预期的 Ruix 运行错误。"""


def strip_subset(font_name: str | None) -> str:
    return SUBSET_RE.sub("", font_name or "").strip()


def has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def tool_version(cmd: list[str]) -> str | None:
    exe = shutil.which(cmd[0])
    if not exe:
        return None
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return exe
    text = (proc.stdout or proc.stderr).strip().splitlines()
    return f"{exe} ({text[0][:120]})" if text else exe


def inspect_environment() -> dict:
    """返回依赖与外部工具状态，供 doctor 命令使用。"""
    modules = {
        name: {
            "available": has_module(name),
            "purpose": purpose,
        }
        for name, purpose in {
            "fitz": "PDF 解析与渲染（PyMuPDF）",
            "pdf2docx": "PDF → DOCX 主转换引擎",
            "docx": "DOCX 结构与后处理（python-docx）",
            "PIL": "图像处理与视觉对比",
            "numpy": "像素级视觉对比",
        }.items()
    }
    tools = {
        "soffice": tool_version(["soffice", "--version"]),
        "libreoffice": tool_version(["libreoffice", "--version"]),
        "ocrmypdf": tool_version(["ocrmypdf", "--version"]),
        "pdftotext": tool_version(["pdftotext", "-v"]),
        "pdfinfo": tool_version(["pdfinfo", "-v"]),
        "tesseract": tool_version(["tesseract", "--version"]),
    }
    warnings: list[str] = []
    if not modules["fitz"]["available"]:
        warnings.append("缺少 PyMuPDF（fitz）：只能使用 poppler 降级分析。")
    if not modules["pdf2docx"]["available"]:
        warnings.append("缺少 pdf2docx：无法使用主转换引擎。")
    if not modules["docx"]["available"]:
        warnings.append("缺少 python-docx：无法做 DOCX 结构化后处理与验收。")
    if not (tools["soffice"] or tools["libreoffice"]):
        warnings.append("未找到 LibreOffice：无法将 DOCX 回渲为 PDF 做视觉对比。")
    if not tools["ocrmypdf"]:
        warnings.append("未找到 ocrmypdf：扫描件需要预先 OCR 或安装该工具。")
    return {
        "python": sys.version.split()[0],
        "modules": modules,
        "tools": tools,
        "warnings": warnings,
    }


def _require_fitz():
    try:
        import fitz  # type: ignore

        return fitz
    except Exception as exc:  # pragma: no cover - 依赖缺失路径
        raise RuixError(
            "缺少依赖 PyMuPDF。请运行 `bash scripts/setup_env.sh` 或安装 requirements.txt。"
        ) from exc


def _columns_hint(blocks: list, page_width: float) -> int:
    """根据文本块横向投影粗略估计分栏数（1 或 2）。"""
    if page_width <= 0:
        return 1
    candidates = []
    for block in blocks:
        if len(block) < 5:
            continue
        x0, y0, x1, y1, text = block[0], block[1], block[2], block[3], block[4]
        if not str(text).strip() or x1 <= x0:
            continue
        if (x1 - x0) > page_width * 0.65:
            continue
        if (y1 - y0) > page_width * 0.9:
            continue
        candidates.append((x0, x1))
    if len(candidates) < 4:
        return 1
    bins = [0] * 100
    for x0, x1 in candidates:
        start = max(0, min(99, int(x0 / page_width * 100)))
        end = max(start, min(99, int(x1 / page_width * 100)))
        for idx in range(start, end + 1):
            bins[idx] += 1
    gaps: list[tuple[int, int]] = []
    idx = 0
    while idx < 100:
        if bins[idx] == 0:
            end = idx
            while end < 100 and bins[end] == 0:
                end += 1
            if idx > 5 and end < 95 and (end - idx) >= 4:
                gaps.append((idx, end))
            idx = end
        else:
            idx += 1
    return 2 if gaps else 1


def _analyze_with_fitz(path: Path, password: str | None) -> dict:
    fitz = _require_fitz()
    try:
        doc = fitz.open(str(path))
    except Exception as exc:
        raise RuixError(f"无法打开 PDF：{path}：{exc}") from exc

    result: dict = {
        "file": str(path),
        "backend": "pymupdf",
        "encrypted": bool(doc.needs_pass),
        "authenticated": not bool(doc.needs_pass),
        "metadata": {},
        "pages": [],
        "summary": {},
        "warnings": [],
    }
    try:
        if doc.needs_pass:
            if not password:
                result["warnings"].append("PDF 已加密，未提供密码，仅返回基本信息。")
                result["summary"] = {
                    "page_count": len(doc),
                    "encrypted": True,
                    "text_pages": 0,
                    "scanned_pages": 0,
                }
                return result
            if not doc.authenticate(password):
                raise RuixError("PDF 密码错误。")
            result["authenticated"] = True

        meta = doc.metadata or {}
        result["metadata"] = {
            key: meta.get(key)
            for key in ("title", "author", "subject", "creator", "producer", "creationDate")
            if meta.get(key)
        }

        fonts: Counter[str] = Counter()
        page_sizes: Counter[str] = Counter()
        total_chars = 0
        total_words = 0
        scanned_pages = 0
        text_pages = 0
        rotated_pages = 0
        total_tables = 0
        total_images = 0
        total_drawings = 0
        columns_pages = 0
        table_detection_supported = False

        for index, page in enumerate(doc):
            rect = page.rect
            width = round(float(rect.width), 2)
            height = round(float(rect.height), 2)
            rotation = int(getattr(page, "rotation", 0) or 0)
            same_orientation = height >= width
            page_sizes[f"{round(width)}x{round(height)}"] += 1
            if rotation % 360 != 0:
                rotated_pages += 1

            try:
                text = page.get_text("text") or ""
            except Exception:
                text = ""
            compact = re.sub(r"\s+", "", text)
            chars = len(compact)
            words = len(re.findall(r"\S+", text))
            total_chars += chars
            total_words += words
            if chars >= 20:
                text_pages += 1

            page_fonts = []
            try:
                for item in page.get_fonts(full=True):
                    base = strip_subset(item[3])
                    if base:
                        page_fonts.append(base)
                        fonts[base] += 1
            except Exception:
                pass

            try:
                images = len(page.get_images(full=True))
            except Exception:
                images = 0
            total_images += images

            try:
                drawings = len(page.get_drawings())
            except Exception:
                drawings = 0
            total_drawings += drawings

            page_tables: list[dict] = []
            try:
                finder = getattr(page, "find_tables", None)
                if callable(finder):
                    table_detection_supported = True
                    found = finder()
                    tables = list(getattr(found, "tables", []) or [])
                    for table in tables:
                        rows = len(getattr(table, "rows", []) or [])
                        header = getattr(table, "header", None)
                        cols = 0
                        row_list = getattr(table, "rows", []) or []
                        if row_list:
                            cols = max(len(getattr(r, "cells", []) or []) for r in row_list)
                        page_tables.append({"rows": rows, "cols": cols, "header": bool(header)})
                    total_tables += len(page_tables)
            except Exception:
                page_tables = []

            try:
                blocks = page.get_text("blocks") or []
            except Exception:
                blocks = []
            columns = _columns_hint(blocks, width)
            if columns > 1:
                columns_pages += 1

            scanned = chars < 20 and images > 0
            if scanned:
                scanned_pages += 1

            result["pages"].append(
                {
                    "page": index + 1,
                    "width_pt": width,
                    "height_pt": height,
                    "orientation": "portrait" if same_orientation else "landscape",
                    "rotation": rotation,
                    "chars": chars,
                    "words": words,
                    "images": images,
                    "drawings": drawings,
                    "tables": page_tables,
                    "columns_hint": columns,
                    "scanned": scanned,
                }
            )

        page_count = len(doc)
        result["summary"] = {
            "page_count": page_count,
            "total_chars": total_chars,
            "total_words": total_words,
            "avg_chars_per_page": round(total_chars / page_count, 1) if page_count else 0,
            "text_pages": text_pages,
            "scanned_pages": scanned_pages,
            "rotated_pages": rotated_pages,
            "columns_pages": columns_pages,
            "page_sizes": dict(page_sizes),
            "fonts": sorted(fonts.keys()),
            "font_usage": dict(fonts.most_common()),
            "table_count": total_tables,
            "table_detection_supported": table_detection_supported,
            "image_count": total_images,
            "drawing_count": total_drawings,
            "encrypted": bool(doc.needs_pass),
        }

        warnings = result["warnings"]
        if scanned_pages:
            warnings.append(
                f"检测到 {scanned_pages}/{page_count} 页疑似扫描页，转换前需要 OCR。"
            )
        if page_count and total_chars == 0:
            warnings.append("PDF 未提取到任何文本，极可能是纯扫描件。")
        if len(page_sizes) > 1:
            warnings.append(
                "页面尺寸不一致：" + "，".join(f"{k}×{v}页" for k, v in page_sizes.items())
                + "；转换后需要逐节核对。"
            )
        if rotated_pages:
            warnings.append(f"{rotated_pages} 页带有页面旋转标记，注意方向与坐标归一化。")
        if columns_pages:
            warnings.append(f"{columns_pages} 页疑似多栏排版，需检查阅读顺序。")
        if total_tables and not table_detection_supported:
            warnings.append("当前 PyMuPDF 不支持表格检测，表格数未知。")
        return result
    finally:
        doc.close()


def _analyze_with_poppler(path: Path) -> dict:
    """无 PyMuPDF 时的降级分析，仅依赖 poppler-utils。"""
    if not shutil.which("pdfinfo") or not shutil.which("pdftotext"):
        raise RuixError(
            "缺少 PyMuPDF 且未找到 pdfinfo/pdftotext，无法分析 PDF。请安装 requirements.txt。"
        )
    info: dict[str, str] = {}
    try:
        proc = subprocess.run(
            ["pdfinfo", str(path)], capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuixError(f"pdfinfo 执行失败：{exc}") from exc
    for line in (proc.stdout or "").splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            info[key.strip()] = value.strip()
    encrypted = info.get("Encrypted", "no").lower().startswith("yes")
    if encrypted:
        return {
            "file": str(path),
            "backend": "poppler",
            "encrypted": True,
            "authenticated": False,
            "metadata": {},
            "pages": [],
            "summary": {"encrypted": True, "page_count": _safe_int(info.get("Pages"))},
            "warnings": ["PDF 已加密，poppler 降级分析无法读取页面内容。"],
        }
    try:
        proc = subprocess.run(
            ["pdftotext", "-layout", str(path), "-"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        raw_text = proc.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        raw_text = ""
    page_texts = raw_text.split("\f")
    page_count = _safe_int(info.get("Pages")) or len([p for p in page_texts if p.strip()])
    sizes = info.get("Page size", "")
    pages = []
    scanned_pages = 0
    total_chars = 0
    for idx in range(max(page_count, 0)):
        text = page_texts[idx] if idx < len(page_texts) else ""
        compact = re.sub(r"\s+", "", text)
        chars = len(compact)
        total_chars += chars
        scanned = chars < 20 and page_count > 0
        if scanned:
            scanned_pages += 1
        pages.append(
            {
                "page": idx + 1,
                "width_pt": None,
                "height_pt": None,
                "orientation": "unknown",
                "rotation": 0,
                "chars": chars,
                "words": len(re.findall(r"\S+", text)),
                "images": None,
                "drawings": None,
                "tables": [],
                "columns_hint": None,
                "scanned": scanned,
            }
        )
    warnings = ["使用 poppler 降级分析：未获取字体、图片、表格与精确页面尺寸。"]
    if scanned_pages:
        warnings.append(f"检测到 {scanned_pages}/{page_count} 页疑似扫描页，需要 OCR。")
    return {
        "file": str(path),
        "backend": "poppler",
        "encrypted": False,
        "authenticated": True,
        "metadata": {"page_size": sizes} if sizes else {},
        "pages": pages,
        "summary": {
            "page_count": page_count,
            "total_chars": total_chars,
            "avg_chars_per_page": round(total_chars / page_count, 1) if page_count else 0,
            "text_pages": max(0, page_count - scanned_pages),
            "scanned_pages": scanned_pages,
            "page_sizes": {sizes: page_count} if sizes else {},
            "fonts": [],
            "table_count": None,
            "image_count": None,
            "encrypted": False,
        },
        "warnings": warnings,
    }


def _safe_int(value: str | None) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def analyze_pdf(path: str | Path, password: str | None = None) -> dict:
    """分析 PDF 并返回可 JSON 序列化的结果。"""
    pdf_path = Path(path)
    if not pdf_path.is_file():
        raise RuixError(f"PDF 文件不存在：{pdf_path}")
    if has_module("fitz"):
        return _analyze_with_fitz(pdf_path, password)
    return _analyze_with_poppler(pdf_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="分析 PDF 结构与排版风险")
    parser.add_argument("pdf", help="输入 PDF 文件")
    parser.add_argument("--password", help="加密 PDF 的密码")
    parser.add_argument("-o", "--out", help="输出 JSON 路径（默认打印到 stdout）")
    args = parser.parse_args(argv)
    try:
        data = analyze_pdf(args.pdf, args.password)
    except RuixError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
        print(f"分析结果已写入 {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
