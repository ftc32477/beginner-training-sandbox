#!/usr/bin/env python3
"""Ruix 转换器：PDF → DOCX，含 OCR 衔接、引擎降级与字体后处理。"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

try:
    from analyzer import RuixError, analyze_pdf, has_module, strip_subset
except ImportError:  # 作为脚本直接运行时
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from analyzer import RuixError, analyze_pdf, has_module, strip_subset  # type: ignore

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")


def parse_font_map(values: list[str] | None) -> dict[str, str]:
    """把 `源字体=目标字体` 列表解析为字典。"""
    mapping: dict[str, str] = {}
    for raw in values or []:
        if "=" not in raw:
            raise RuixError(f"--font-map 需要 `源字体=目标字体` 格式，收到：{raw}")
        src, dst = raw.split("=", 1)
        src, dst = src.strip(), dst.strip()
        if not src or not dst:
            raise RuixError(f"--font-map 两侧都不能为空：{raw}")
        mapping[src] = dst
    return mapping


def validate_docx(path: Path) -> None:
    """确认输出是合法 DOCX（ZIP 且含 word/document.xml）。"""
    if not path.is_file() or path.stat().st_size == 0:
        raise RuixError(f"输出 DOCX 不存在或为空：{path}")
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            if "word/document.xml" not in names:
                raise RuixError(f"输出文件不是合法 DOCX（缺少 word/document.xml）：{path}")
            bad = archive.testzip()
            if bad:
                raise RuixError(f"输出 DOCX 压缩包损坏：{bad}")
    except zipfile.BadZipFile as exc:
        raise RuixError(f"输出文件不是合法 ZIP/DOCX：{path}") from exc


def _find_soffice() -> str | None:
    return shutil.which("soffice") or shutil.which("libreoffice")


def _run_ocr(pdf: Path, out_pdf: Path) -> tuple[bool, str]:
    exe = shutil.which("ocrmypdf")
    if not exe:
        return False, "未找到 ocrmypdf，无法自动 OCR；请先 OCR 或安装 ocrmypdf。"
    cmd = [exe, "--skip-text", "--output-type", "pdf", str(pdf), str(out_pdf)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"ocrmypdf 执行失败：{exc}"
    if proc.returncode != 0 or not out_pdf.is_file() or out_pdf.stat().st_size == 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        tail = detail[-1][:300] if detail else f"退出码 {proc.returncode}"
        return False, f"ocrmypdf 转换失败：{tail}"
    return True, ""


def _convert_with_pdf2docx(
    pdf: Path,
    docx: Path,
    password: str | None,
    start: int,
    end: int | None,
) -> str:
    try:
        from pdf2docx import Converter  # type: ignore
    except ImportError as exc:
        raise RuixError("缺少依赖 pdf2docx，请安装 requirements.txt。") from exc
    converter = None
    try:
        if password:
            try:
                converter = Converter(str(pdf), password=password)
            except TypeError as exc:
                raise RuixError("当前 pdf2docx 版本不支持密码参数，请先解密 PDF。") from exc
        else:
            converter = Converter(str(pdf))
        kwargs: dict = {"start": max(0, start)}
        if end is not None:
            kwargs["end"] = end
        converter.convert(str(docx), **kwargs)
    except RuixError:
        raise
    except Exception as exc:
        raise RuixError(f"pdf2docx 转换失败：{exc}") from exc
    finally:
        if converter is not None:
            try:
                converter.close()
            except Exception:
                pass
    return "pdf2docx"


def _convert_with_libreoffice(pdf: Path, docx: Path) -> str:
    exe = _find_soffice()
    if not exe:
        raise RuixError("未找到 LibreOffice，无法使用降级引擎。")
    with tempfile.TemporaryDirectory(prefix="ruix-lo-") as tmp:
        tmp_path = Path(tmp)
        cmd = [
            exe,
            "--headless",
            "--norestore",
            "--convert-to",
            "docx",
            "--outdir",
            str(tmp_path),
            str(pdf),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuixError(f"LibreOffice 转换失败：{exc}") from exc
        candidate = tmp_path / (pdf.stem + ".docx")
        if proc.returncode != 0 or not candidate.is_file():
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            tail = detail[-1][:300] if detail else f"退出码 {proc.returncode}"
            raise RuixError(f"LibreOffice 未生成 DOCX：{tail}")
        shutil.copyfile(candidate, docx)
    return "libreoffice"


def _iter_runs(document):
    """遍历正文、表格、页眉页脚中的文字 run。"""
    visited = set()

    def add_paragraph(paragraph):
        for run in paragraph.runs:
            key = id(run._element)
            if key not in visited:
                visited.add(key)
                yield run

    for paragraph in document.paragraphs:
        yield from add_paragraph(paragraph)

    def walk_tables(tables):
        for table in tables:
            for row in table.rows:
                for cell in row.cells:
                    for paragraph in cell.paragraphs:
                        yield from add_paragraph(paragraph)
                    yield from walk_tables(cell.tables)

    yield from walk_tables(document.tables)
    for section in document.sections:
        for container in (section.header, section.footer):
            try:
                for paragraph in container.paragraphs:
                    yield from add_paragraph(paragraph)
                yield from walk_tables(container.tables)
            except Exception:
                continue


def apply_font_map(docx: Path, font_map: dict[str, str]) -> int:
    """按字体映射修改 DOCX；对中文 run 同时设置 eastAsia 字体。"""
    if not font_map:
        return 0
    if not has_module("docx"):
        raise RuixError("缺少 python-docx，无法执行字体映射。")
    try:
        from docx import Document  # type: ignore
        from docx.oxml.ns import qn  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise RuixError("缺少依赖 python-docx。") from exc

    normalized = {strip_subset(k).lower(): v for k, v in font_map.items()}
    document = Document(str(docx))
    changed = 0
    for run in _iter_runs(document):
        current = run.font.name or ""
        target = normalized.get(strip_subset(current).lower())
        has_cjk = bool(CJK_RE.search(run.text or ""))
        if not target and has_cjk:
            target = normalized.get("__cjk__")
        if not target:
            continue
        run.font.name = target
        rpr = run._element.get_or_add_rPr()
        rfonts = rpr.find(qn("w:rFonts"))
        if rfonts is None:
            from docx.oxml import OxmlElement  # type: ignore

            rfonts = OxmlElement("w:rFonts")
            rpr.insert(0, rfonts)
        if has_cjk or CJK_RE.search(target):
            rfonts.set(qn("w:eastAsia"), target)
        changed += 1
    document.save(str(docx))
    return changed


def convert_pdf(
    pdf: str | Path,
    docx: str | Path,
    *,
    password: str | None = None,
    start: int = 0,
    end: int | None = None,
    ocr: str = "auto",
    font_map: dict[str, str] | None = None,
    overwrite: bool = False,
    allow_fallback: bool = True,
) -> dict:
    """执行 PDF → DOCX 转换并返回结果元数据。"""
    pdf_path = Path(pdf)
    out_path = Path(docx)
    if not pdf_path.is_file():
        raise RuixError(f"输入 PDF 不存在：{pdf_path}")
    if pdf_path.resolve() == out_path.resolve():
        raise RuixError("输出路径不能与输入 PDF 相同，避免覆盖原件。")
    if out_path.exists() and not overwrite:
        raise RuixError(f"输出文件已存在：{out_path}（如确需覆盖请加 --overwrite）")
    if start < 0:
        raise RuixError("--start 不能小于 0。")
    if end is not None and end < start:
        raise RuixError("--end 不能小于 --start。")
    if ocr not in {"auto", "always", "never"}:
        raise RuixError("--ocr 只能是 auto / always / never。")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    ocr_used = False
    engine = ""

    analysis = None
    try:
        analysis = analyze_pdf(pdf_path, password)
    except RuixError as exc:
        warnings.append(f"转换前分析失败：{exc}")

    if analysis is not None:
        if analysis.get("encrypted") and not analysis.get("authenticated"):
            raise RuixError("PDF 已加密且未通过密码认证，请使用 --password 提供正确密码。")
        for warning in analysis.get("warnings", []):
            if "扫描" in warning or "多栏" in warning or "旋转" in warning or "尺寸不一致" in warning:
                warnings.append(warning)

    scanned_pages = 0
    if analysis is not None:
        scanned_pages = int(analysis.get("summary", {}).get("scanned_pages") or 0)
    needs_ocr = ocr == "always" or (ocr == "auto" and scanned_pages > 0)

    with tempfile.TemporaryDirectory(prefix="ruix-convert-") as tmp:
        source = pdf_path
        if needs_ocr:
            if analysis is not None and analysis.get("encrypted"):
                warnings.append("加密 PDF 未执行自动 OCR；请先解密/OCR 后再转换。")
            else:
                ocr_target = Path(tmp) / "ocr.pdf"
                ok, reason = _run_ocr(pdf_path, ocr_target)
                if ok:
                    source = ocr_target
                    ocr_used = True
                elif ocr == "always":
                    raise RuixError(reason)
                else:
                    warnings.append(reason)

        errors: list[str] = []
        try:
            engine = _convert_with_pdf2docx(source, out_path, password, start, end)
        except RuixError as exc:
            errors.append(str(exc))
            if allow_fallback and _find_soffice():
                try:
                    engine = _convert_with_libreoffice(source, out_path)
                    warnings.append(
                        "pdf2docx 不可用，已降级到 LibreOffice；版式还原精度较低，必须人工复核。"
                    )
                except RuixError as fallback_exc:
                    errors.append(str(fallback_exc))
            if not engine:
                raise RuixError("；".join(errors))

    validate_docx(out_path)
    changed_runs = 0
    if font_map:
        changed_runs = apply_font_map(out_path, font_map)
    validate_docx(out_path)

    result = {
        "input": str(pdf_path),
        "output": str(out_path),
        "engine": engine,
        "ocr_used": ocr_used,
        "font_map_applied": font_map or {},
        "runs_font_changed": changed_runs,
        "output_bytes": out_path.stat().st_size,
        "analysis_summary": (analysis or {}).get("summary", {}),
        "warnings": warnings,
    }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="使用 Ruix 将 PDF 转为 DOCX")
    parser.add_argument("pdf", help="输入 PDF 文件")
    parser.add_argument("-o", "--output", required=True, help="输出 DOCX 文件")
    parser.add_argument("--password", help="加密 PDF 的密码")
    parser.add_argument("--start", type=int, default=0, help="起始页（0 起，默认 0）")
    parser.add_argument("--end", type=int, default=None, help="结束页（不含，默认全部）")
    parser.add_argument("--ocr", choices=["auto", "always", "never"], default="auto")
    parser.add_argument(
        "--font-map",
        action="append",
        default=[],
        metavar="SRC=DST",
        help="字体映射，可重复，例如 --font-map 'SimSun=SimSun'",
    )
    parser.add_argument("--overwrite", action="store_true", help="允许覆盖已存在的输出文件")
    parser.add_argument(
        "--no-fallback", action="store_true", help="禁用 LibreOffice 降级引擎"
    )
    parser.add_argument("-r", "--report", help="可选：写入转换报告 JSON")
    args = parser.parse_args(argv)
    try:
        font_map = parse_font_map(args.font_map)
        data = convert_pdf(
            args.pdf,
            args.output,
            password=args.password,
            start=args.start,
            end=args.end,
            ocr=args.ocr,
            font_map=font_map,
            overwrite=args.overwrite,
            allow_fallback=not args.no_fallback,
        )
    except RuixError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
