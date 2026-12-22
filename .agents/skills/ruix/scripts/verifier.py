#!/usr/bin/env python3
"""Ruix 验收器：对比 PDF 与转换后的 DOCX 的文本、结构与视觉还原度。"""
from __future__ import annotations

import argparse
import difflib
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from collections import Counter
from pathlib import Path

try:
    from analyzer import RuixError, analyze_pdf, has_module, strip_subset
except ImportError:  # 作为脚本直接运行时
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from analyzer import RuixError, analyze_pdf, has_module, strip_subset  # type: ignore

TEXT_PASS = {"recall": 0.97, "similarity": 0.98, "precision": 0.95}
TEXT_FAIL = {"recall": 0.90, "similarity": 0.90}
VISUAL_PASS_MAE = 12.0
VISUAL_FAIL_MAE = 60.0


def normalize_text(text: str | None) -> str:
    """归一化用于相似度比较的文本：NFKC、小写、去空白与软连字符。"""
    value = unicodedata.normalize("NFKC", text or "")
    value = value.replace("\u00ad", "").replace("\ufeff", "")
    value = value.lower()
    return re.sub(r"\s+", "", value)


def text_similarity(pdf_text: str, docx_text: str) -> dict:
    """计算字符级相似度、召回率与精确率。"""
    left = normalize_text(pdf_text)
    right = normalize_text(docx_text)
    if not left and not right:
        return {
            "pdf_chars": 0,
            "docx_chars": 0,
            "matched_chars": 0,
            "similarity": 1.0,
            "recall": 1.0,
            "precision": 1.0,
        }
    if not left or not right:
        matched = 0
        similarity = 0.0
    else:
        matcher = difflib.SequenceMatcher(None, left, right)
        blocks = matcher.get_matching_blocks()
        matched = sum(block.size for block in blocks)
        similarity = round(matcher.ratio(), 4)
    return {
        "pdf_chars": len(left),
        "docx_chars": len(right),
        "matched_chars": matched,
        "similarity": similarity,
        "recall": round(matched / len(left), 4) if left else 0.0,
        "precision": round(matched / len(right), 4) if right else 0.0,
    }


def _line_diff_samples(pdf_text: str, docx_text: str, limit: int = 8) -> dict:
    """给出少量缺失/多余行样例，方便定位问题。"""
    def clean(text: str) -> list[str]:
        result = []
        for raw in (text or "").splitlines():
            line = re.sub(r"[ \t]+", " ", raw).strip()
            if line:
                result.append(line)
        return result

    pdf_lines = clean(pdf_text)
    docx_lines = clean(docx_text)
    missing = [
        line
        for line in difflib.unified_diff(pdf_lines, docx_lines, n=0, lineterm="")
        if line.startswith("-") and not line.startswith("---")
    ]
    extra = [
        line
        for line in difflib.unified_diff(pdf_lines, docx_lines, n=0, lineterm="")
        if line.startswith("+") and not line.startswith("+++")
    ]
    return {
        "missing_lines_sample": [line[1:][:160] for line in missing[:limit]],
        "extra_lines_sample": [line[1:][:160] for line in extra[:limit]],
    }


def read_pdf_text(path: str | Path, password: str | None = None) -> str:
    pdf_path = Path(path)
    if has_module("fitz"):
        import fitz  # type: ignore

        doc = fitz.open(str(pdf_path))
        try:
            if doc.needs_pass:
                if not password or not doc.authenticate(password):
                    raise RuixError("PDF 已加密，缺少正确密码，无法提取文本。")
            return "\n\f\n".join((page.get_text("text") or "") for page in doc)
        finally:
            doc.close()
    if not shutil.which("pdftotext"):
        raise RuixError("缺少 PyMuPDF 且未找到 pdftotext，无法读取 PDF 文本。")
    proc = subprocess.run(
        ["pdftotext", "-layout", str(pdf_path), "-"],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0:
        raise RuixError(f"pdftotext 失败：{(proc.stderr or '').strip()[:200]}")
    return proc.stdout or ""


def _read_docx_blocks(document):
    from docx.table import Table  # type: ignore
    from docx.text.paragraph import Paragraph  # type: ignore

    for child in document.element.body.iterchildren():
        tag = str(child.tag)
        if tag.endswith("}p"):
            yield Paragraph(child, document)
        elif tag.endswith("}tbl"):
            yield Table(child, document)


def read_docx_info(path: str | Path) -> dict:
    """读取 DOCX 的文本、段落、表格、图片、字体与节设置。"""
    if not has_module("docx"):
        raise RuixError("缺少 python-docx，无法读取 DOCX；请安装 requirements.txt。")
    from docx import Document  # type: ignore
    from docx.oxml.ns import qn  # type: ignore

    document = Document(str(path))
    texts: list[str] = []
    paragraphs: list[dict] = []
    heading_count = 0
    paragraph_count = 0

    for block in _read_docx_blocks(document):
        if hasattr(block, "rows") and hasattr(block, "columns"):
            rows = []
            for row in block.rows:
                seen = set()
                cells = []
                for cell in row.cells:
                    key = id(cell._tc)
                    if key in seen:
                        continue
                    seen.add(key)
                    cells.append(cell.text)
                rows.append("\t".join(cells))
            texts.append("\n".join(rows))
            continue
        text = block.text or ""
        style_name = (block.style.name if block.style is not None else "") or ""
        is_heading = style_name.lower().startswith("heading") or "标题" in style_name
        if style_name.lower() == "title":
            is_heading = True
        if is_heading:
            heading_count += 1
        if text.strip():
            paragraph_count += 1
        paragraphs.append(
            {
                "style": style_name,
                "text": text[:120],
                "heading": is_heading,
            }
        )
        texts.append(text)

    tables = []
    for table in document.tables:
        rows = len(table.rows)
        cols = max((len(row.cells) for row in table.rows), default=0)
        tables.append({"rows": rows, "cols": cols})

    image_parts = []
    try:
        for part in document.part.related_parts.values():
            content_type = getattr(part, "content_type", "")
            if content_type.startswith("image/"):
                image_parts.append(content_type)
    except Exception:
        pass

    fonts: Counter[str] = Counter()
    font_sizes: Counter[float] = Counter()
    visited = set()

    def collect_runs(paragraphs_iter):
        for paragraph in paragraphs_iter:
            for run in paragraph.runs:
                key = id(run._element)
                if key in visited:
                    continue
                visited.add(key)
                if run.font.name:
                    fonts[strip_subset(run.font.name)] += 1
                if run.font.size is not None:
                    try:
                        font_sizes[round(float(run.font.size.pt), 1)] += 1
                    except Exception:
                        pass
                try:
                    rpr = run._element.rPr
                    if rpr is not None:
                        rfonts = rpr.rFonts
                        if rfonts is not None:
                            east = rfonts.get(qn("w:eastAsia"))
                            if east:
                                fonts[strip_subset(east)] += 1
                except Exception:
                    pass

    def all_paragraphs():
        for paragraph in document.paragraphs:
            yield paragraph
        for table in document.tables:
            for row in table.rows:
                for cell in row.cells:
                    for paragraph in cell.paragraphs:
                        yield paragraph
        for section in document.sections:
            for container in (section.header, section.footer):
                try:
                    for paragraph in container.paragraphs:
                        yield paragraph
                except Exception:
                    continue

    collect_runs(all_paragraphs())

    sections = []
    for section in document.sections:
        def pt(value):
            try:
                return round(float(value.pt), 2)
            except Exception:
                return None

        sections.append(
            {
                "width_pt": pt(section.page_width),
                "height_pt": pt(section.page_height),
                "orientation": str(section.orientation),
                "margins_pt": {
                    "top": pt(section.top_margin),
                    "bottom": pt(section.bottom_margin),
                    "left": pt(section.left_margin),
                    "right": pt(section.right_margin),
                },
            }
        )

    return {
        "text": "\n".join(texts),
        "paragraph_count": paragraph_count,
        "heading_count": heading_count,
        "paragraphs_sample": paragraphs[:20],
        "tables": tables,
        "table_count": len(tables),
        "image_count": len(image_parts),
        "fonts": sorted(fonts.keys()),
        "font_usage": dict(fonts.most_common()),
        "font_sizes": {str(k): v for k, v in font_sizes.most_common()},
        "sections": sections,
    }


def estimate_pdf_margins(path: str | Path, password: str | None = None) -> dict | None:
    if not has_module("fitz"):
        return None
    try:
        import fitz  # type: ignore

        doc = fitz.open(str(path))
    except Exception:
        return None
    try:
        if doc.needs_pass and (not password or not doc.authenticate(password)):
            return None
        lefts, tops, rights, bottoms = [], [], [], []
        for page in doc:
            width, height = page.rect.width, page.rect.height
            for block in page.get_text("blocks") or []:
                if len(block) < 5 or not str(block[4]).strip():
                    continue
                x0, y0, x1, y1 = (float(block[0]), float(block[1]), float(block[2]), float(block[3]))
                lefts.append(x0)
                tops.append(y0)
                rights.append(width - x1)
                bottoms.append(height - y1)
        if not lefts:
            return None

        def median(values: list[float]) -> float:
            ordered = sorted(values)
            mid = len(ordered) // 2
            if len(ordered) % 2:
                return round(ordered[mid], 2)
            return round((ordered[mid - 1] + ordered[mid]) / 2, 2)

        return {
            "top": median(tops),
            "bottom": median(bottoms),
            "left": median(lefts),
            "right": median(rights),
        }
    finally:
        doc.close()


def render_docx_to_pdf(docx: str | Path, outdir: str | Path) -> tuple[Path | None, str]:
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        return None, "未找到 LibreOffice/soffice，无法将 DOCX 回渲为 PDF。"
    out_path = Path(outdir)
    out_path.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe,
        "--headless",
        "--norestore",
        "--convert-to",
        "pdf",
        "--outdir",
        str(out_path),
        str(docx),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"LibreOffice 渲染失败：{exc}"
    candidate = out_path / (Path(docx).stem + ".pdf")
    if proc.returncode != 0 or not candidate.is_file() or candidate.stat().st_size == 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        tail = detail[-1][:300] if detail else f"退出码 {proc.returncode}"
        return None, f"LibreOffice 未生成 PDF：{tail}"
    return candidate, ""


def visual_compare(
    pdf_path: str | Path,
    rendered_pdf: str | Path,
    *,
    dpi: int = 96,
    max_pages: int = 30,
) -> dict:
    if not has_module("fitz") or not has_module("numpy"):
        return {
            "checked": False,
            "reason": "缺少 PyMuPDF 或 numpy，无法做视觉对比。",
            "pages_compared": 0,
            "mae": None,
            "per_page_mae": [],
            "blank_pages": [],
        }
    try:
        import fitz  # type: ignore
        import numpy as np  # type: ignore
        from PIL import Image  # type: ignore
    except Exception as exc:
        return {
            "checked": False,
            "reason": f"视觉依赖导入失败：{exc}",
            "pages_compared": 0,
            "mae": None,
            "per_page_mae": [],
            "blank_pages": [],
        }
    try:
        doc_a = fitz.open(str(pdf_path))
        doc_b = fitz.open(str(rendered_pdf))
    except Exception as exc:
        return {
            "checked": False,
            "reason": f"无法打开用于视觉对比的 PDF：{exc}",
            "pages_compared": 0,
            "mae": None,
            "per_page_mae": [],
            "blank_pages": [],
        }
    try:
        total = min(len(doc_a), len(doc_b), max_pages)
        per_page: list[float] = []
        blank_pages: list[int] = []
        for index in range(total):
            page_a = doc_a[index]
            page_b = doc_b[index]
            pix_a = page_a.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
            pix_b = page_b.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
            arr_a = np.frombuffer(pix_a.samples, dtype=np.uint8).reshape(
                pix_a.height, pix_a.width
            )
            arr_b = np.frombuffer(pix_b.samples, dtype=np.uint8).reshape(
                pix_b.height, pix_b.width
            )
            if arr_a.shape != arr_b.shape:
                img_b = Image.fromarray(arr_b).resize(
                    (arr_a.shape[1], arr_a.shape[0]), Image.Resampling.BILINEAR
                )
                arr_b = np.asarray(img_b, dtype=np.uint8)
            if float(arr_b.std()) < 1.0 and float(arr_a.std()) > 2.0:
                blank_pages.append(index + 1)
            diff = np.abs(arr_a.astype(np.int16) - arr_b.astype(np.int16))
            per_page.append(round(float(diff.mean()), 2))
        mae = round(sum(per_page) / len(per_page), 2) if per_page else None
        return {
            "checked": total > 0,
            "reason": "" if total > 0 else "没有可对比的页面。",
            "pdf_pages": len(doc_a),
            "rendered_pages": len(doc_b),
            "pages_compared": total,
            "max_pages": max_pages,
            "dpi": dpi,
            "mae": mae,
            "per_page_mae": per_page,
            "blank_pages": blank_pages,
        }
    finally:
        doc_a.close()
        doc_b.close()


def _page_count(path: str | Path, password: str | None = None) -> int | None:
    if has_module("fitz"):
        try:
            import fitz  # type: ignore

            doc = fitz.open(str(path))
            try:
                if doc.needs_pass and (not password or not doc.authenticate(password)):
                    return None
                return len(doc)
            finally:
                doc.close()
        except Exception:
            pass
    if shutil.which("pdfinfo"):
        try:
            proc = subprocess.run(
                ["pdfinfo", str(path)], capture_output=True, text=True, timeout=60
            )
            for line in (proc.stdout or "").splitlines():
                if line.lower().startswith("pages:"):
                    return int(line.split(":", 1)[1].strip())
        except Exception:
            pass
    return None


def verify(
    pdf: str | Path,
    docx: str | Path,
    *,
    password: str | None = None,
    render: bool = True,
    rendered_pdf: str | Path | None = None,
) -> dict:
    """对比源 PDF 与输出 DOCX，返回验收报告。"""
    pdf_path = Path(pdf)
    docx_path = Path(docx)
    if not pdf_path.is_file():
        raise RuixError(f"源 PDF 不存在：{pdf_path}")
    if not docx_path.is_file():
        raise RuixError(f"待验收 DOCX 不存在：{docx_path}")
    if docx_path.stat().st_size == 0:
        raise RuixError(f"待验收 DOCX 为空文件：{docx_path}")

    warnings: list[str] = []
    analysis = analyze_pdf(pdf_path, password)
    for warning in analysis.get("warnings", []):
        warnings.append(warning)

    pdf_text = read_pdf_text(pdf_path, password)
    docx_info = read_docx_info(docx_path)
    docx_text = docx_info["text"]

    text_metrics = text_similarity(pdf_text, docx_text)
    text_metrics.update(_line_diff_samples(pdf_text, docx_text))

    pdf_pages = analysis.get("summary", {}).get("page_count")
    docx_pages = _page_count(docx_path)

    pdf_sizes = analysis.get("summary", {}).get("page_sizes", {}) or {}
    size_mismatches = []
    if pdf_sizes and docx_info["sections"]:
        for idx, section in enumerate(docx_info["sections"], start=1):
            width = section.get("width_pt")
            height = section.get("height_pt")
            if width is None or height is None:
                continue
            matched = False
            for size_key in pdf_sizes:
                try:
                    key_w, key_h = [float(part) for part in size_key.split("x", 1)]
                except (ValueError, AttributeError):
                    continue
                if abs(key_w - width) <= 3.0 and abs(key_h - height) <= 3.0:
                    matched = True
                    break
            if not matched:
                size_mismatches.append(
                    {
                        "section": idx,
                        "width_pt": width,
                        "height_pt": height,
                    }
                )
        geometry_size_ok = not size_mismatches
    else:
        geometry_size_ok = None

    pdf_margins = estimate_pdf_margins(pdf_path, password)
    docx_margins = (
        docx_info["sections"][0]["margins_pt"] if docx_info["sections"] else None
    )

    pdf_tables = analysis.get("summary", {}).get("table_count")
    if pdf_tables is None:
        tables_ok = None
    else:
        tables_ok = int(pdf_tables) == int(docx_info["table_count"])

    pdf_images = analysis.get("summary", {}).get("image_count")
    if pdf_images is None:
        images_ok = None
    else:
        images_ok = int(docx_info["image_count"]) >= max(1, int(pdf_images) - 1) or int(
            pdf_images
        ) == 0 and int(docx_info["image_count"]) == 0

    pdf_fonts = set(analysis.get("summary", {}).get("fonts", []))
    docx_fonts = set(docx_info["fonts"])
    unmapped_fonts = sorted(
        font for font in pdf_fonts if strip_subset(font) not in docx_fonts
    )

    rendered_path: Path | None = None
    visual = {
        "checked": False,
        "reason": "未请求渲染对比。",
        "pages_compared": 0,
        "mae": None,
        "per_page_mae": [],
        "blank_pages": [],
    }
    with tempfile.TemporaryDirectory(prefix="ruix-verify-") as temp_dir:
        if rendered_pdf:
            candidate = Path(rendered_pdf)
            if candidate.is_file():
                rendered_path = candidate
            else:
                warnings.append(f"指定的渲染 PDF 不存在：{candidate}")
        elif render:
            rendered_path, render_reason = render_docx_to_pdf(docx_path, temp_dir)
            if rendered_path is None:
                warnings.append(render_reason)
        if rendered_path is not None:
            docx_pages = _page_count(rendered_path) or docx_pages
            visual = visual_compare(pdf_path, rendered_path, dpi=96, max_pages=30)
            if not visual.get("checked") and visual.get("reason"):
                warnings.append(str(visual["reason"]))

    reasons: list[str] = []
    fail = False

    if text_metrics["pdf_chars"] > 0 and text_metrics["docx_chars"] == 0:
        fail = True
        reasons.append("DOCX 未提取到任何文字，但 PDF 含文本。")
    if text_metrics["recall"] < TEXT_FAIL["recall"] or text_metrics["similarity"] < TEXT_FAIL["similarity"]:
        fail = True
        reasons.append(
            f"文本召回率 {text_metrics['recall']} / 相似度 {text_metrics['similarity']} "
            f"低于失败阈值 {TEXT_FAIL['recall']} / {TEXT_FAIL['similarity']}。"
        )
    elif (
        text_metrics["recall"] < TEXT_PASS["recall"]
        or text_metrics["similarity"] < TEXT_PASS["similarity"]
        or text_metrics["precision"] < TEXT_PASS["precision"]
    ):
        reasons.append(
            f"文本指标未达通过阈值（recall {text_metrics['recall']} < {TEXT_PASS['recall']} "
            f"或 similarity {text_metrics['similarity']} < {TEXT_PASS['similarity']} "
            f"或 precision {text_metrics['precision']} < {TEXT_PASS['precision']}）。"
        )

    if pdf_pages and docx_pages:
        allowed = max(1, math.ceil(pdf_pages * 0.1))
        if abs(pdf_pages - docx_pages) > allowed:
            fail = True
            reasons.append(f"页数差异过大：PDF {pdf_pages} 页，DOCX {docx_pages} 页。")
        elif pdf_pages != docx_pages:
            reasons.append(f"页数不完全一致：PDF {pdf_pages} 页，DOCX {docx_pages} 页。")
    elif pdf_pages and docx_pages is None:
        warnings.append("未能确定 DOCX 页数（未渲染且无法估算）。")

    if geometry_size_ok is False:
        reasons.append(f"DOCX 有 {len(size_mismatches)} 个节的页面尺寸与 PDF 不匹配。")
    if tables_ok is False:
        reasons.append(f"表格数量不一致：PDF {pdf_tables}，DOCX {docx_info['table_count']}。")
    if images_ok is False:
        reasons.append(f"图片数量异常：PDF {pdf_images}，DOCX {docx_info['image_count']}。")
    if visual.get("checked"):
        mae = visual.get("mae")
        if visual.get("blank_pages"):
            fail = True
            reasons.append(f"渲染后发现空白页（疑似内容丢失）：{visual['blank_pages']}。")
        if mae is not None:
            if mae > VISUAL_FAIL_MAE:
                fail = True
                reasons.append(f"视觉平均像素误差 {mae} 过高（>{VISUAL_FAIL_MAE}）。")
            elif mae > VISUAL_PASS_MAE:
                reasons.append(
                    f"视觉平均像素误差 {mae} 超过通过阈值 {VISUAL_PASS_MAE}，需要人工复核。"
                )
        if (
            visual.get("rendered_pages") is not None
            and visual.get("pdf_pages") is not None
            and visual["rendered_pages"] != visual["pdf_pages"]
        ):
            reasons.append(
                f"渲染页数不一致：PDF {visual['pdf_pages']} 页，DOCX 渲染 {visual['rendered_pages']} 页。"
            )
    else:
        warnings.append("未完成视觉检查：只能确认文本与结构，不能确认版式完全准确。")

    pass_conditions = (
        not fail
        and text_metrics["recall"] >= TEXT_PASS["recall"]
        and text_metrics["similarity"] >= TEXT_PASS["similarity"]
        and text_metrics["precision"] >= TEXT_PASS["precision"]
        and geometry_size_ok is not False
        and tables_ok is not False
        and images_ok is not False
        and visual.get("checked") is True
        and (visual.get("mae") is None or visual.get("mae") <= VISUAL_PASS_MAE)
        and not visual.get("blank_pages")
        and (pdf_pages == docx_pages if pdf_pages and docx_pages else True)
    )
    if fail:
        status = "fail"
    elif pass_conditions:
        status = "pass"
    else:
        status = "review"

    if unmapped_fonts:
        warnings.append("PDF 字体未在 DOCX 中出现： " + ", ".join(unmapped_fonts[:12]))

    report = {
        "schema": "ruix.verify.v1",
        "status": status,
        "visual_checked": bool(visual.get("checked")),
        "text": text_metrics,
        "pages": {"pdf": pdf_pages, "docx": docx_pages},
        "geometry": {
            "pdf_page_sizes": pdf_sizes,
            "docx_sections": docx_info["sections"],
            "size_match": geometry_size_ok,
            "size_mismatches": size_mismatches,
            "pdf_estimated_margins_pt": pdf_margins,
            "docx_first_section_margins_pt": docx_margins,
        },
        "objects": {
            "tables": {"pdf": pdf_tables, "docx": docx_info["table_count"], "ok": tables_ok},
            "images": {"pdf": pdf_images, "docx": docx_info["image_count"], "ok": images_ok},
            "docx_paragraphs": docx_info["paragraph_count"],
            "docx_headings": docx_info["heading_count"],
            "docx_tables": docx_info["tables"],
        },
        "fonts": {
            "pdf": sorted(pdf_fonts),
            "docx": docx_info["fonts"],
            "unmapped": unmapped_fonts,
            "docx_sizes": docx_info["font_sizes"],
        },
        "visual": visual,
        "reasons": reasons,
        "warnings": warnings,
        "inputs": {"pdf": str(pdf_path), "docx": str(docx_path)},
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="验收 PDF 与转换后 DOCX 的排版还原度")
    parser.add_argument("pdf", help="源 PDF")
    parser.add_argument("docx", help="转换后的 DOCX")
    parser.add_argument("--password", help="加密 PDF 的密码")
    parser.add_argument("-o", "--report", help="输出 JSON 报告路径（默认打印到 stdout）")
    parser.add_argument("--render", dest="render", action="store_true", default=True)
    parser.add_argument("--no-render", dest="render", action="store_false")
    parser.add_argument("--rendered-pdf", help="已有 DOCX 渲染 PDF 时直接使用")
    args = parser.parse_args(argv)
    try:
        report = verify(
            args.pdf,
            args.docx,
            password=args.password,
            render=args.render,
            rendered_pdf=args.rendered_pdf,
        )
    except RuixError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
        print(
            f"验收完成：status={report['status']}，"
            f"visual_checked={report['visual_checked']}，报告：{args.report}"
        )
    else:
        print(text)
    return 0 if report["status"] in {"pass", "review"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
