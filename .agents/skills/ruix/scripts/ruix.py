#!/usr/bin/env python3
"""Ruix 统一命令行入口：检查环境、分析 PDF、转换 DOCX、验收与一键运行。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from analyzer import RuixError, analyze_pdf, inspect_environment  # noqa: E402
from converter import convert_pdf, parse_font_map  # noqa: E402
from verifier import verify  # noqa: E402

VERSION = "1.0.0"


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_doctor(_args: argparse.Namespace) -> int:
    env = inspect_environment()
    _print_json(env)
    if env["warnings"]:
        print("\n提示：", file=sys.stderr)
        for warning in env["warnings"]:
            print(f"- {warning}", file=sys.stderr)
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    data = analyze_pdf(args.pdf, args.password)
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
        print(f"分析结果已写入 {args.out}")
    else:
        print(text)
    return 0


def cmd_convert(args: argparse.Namespace) -> int:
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
    if args.report:
        Path(args.report).write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    _print_json(data)
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    report = verify(
        args.pdf,
        args.docx,
        password=args.password,
        render=args.render,
        rendered_pdf=args.rendered_pdf,
    )
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
        print(
            f"验收完成：status={report['status']}，visual_checked={report['visual_checked']}"
        )
    else:
        print(text)
    return 0 if report["status"] in {"pass", "review"} else 1


def cmd_run(args: argparse.Namespace) -> int:
    analysis = analyze_pdf(args.pdf, args.password)
    if args.analysis_out:
        Path(args.analysis_out).write_text(
            json.dumps(analysis, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    font_map = parse_font_map(args.font_map)
    conversion = convert_pdf(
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
    verification = verify(
        args.pdf,
        args.output,
        password=args.password,
        render=args.render,
        rendered_pdf=args.rendered_pdf,
    )
    combined = {
        "schema": "ruix.run.v1",
        "input": str(args.pdf),
        "output": str(args.output),
        "analysis": analysis,
        "conversion": conversion,
        "verification": verification,
    }
    text = json.dumps(combined, ensure_ascii=False, indent=2)
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
        print(
            f"运行完成：status={verification['status']}，"
            f"visual_checked={verification['visual_checked']}，报告：{args.report}"
        )
    else:
        print(text)
    return 0 if verification["status"] in {"pass", "review"} else 1


def add_pdf_convert_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--password", help="加密 PDF 的密码")
    parser.add_argument("--start", type=int, default=0, help="起始页（0 起）")
    parser.add_argument("--end", type=int, default=None, help="结束页（不含）")
    parser.add_argument("--ocr", choices=["auto", "always", "never"], default="auto")
    parser.add_argument(
        "--font-map",
        action="append",
        default=[],
        metavar="SRC=DST",
        help="字体映射，可重复，例如 --font-map 'SimSun=SimSun'",
    )
    parser.add_argument("--overwrite", action="store_true", help="允许覆盖已存在的输出文件")
    parser.add_argument("--no-fallback", action="store_true", help="禁用 LibreOffice 降级引擎")


def add_verify_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--render", dest="render", action="store_true", default=True)
    parser.add_argument("--no-render", dest="render", action="store_false")
    parser.add_argument("--rendered-pdf", help="已有的 DOCX 渲染 PDF 路径")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ruix",
        description="Ruix：PDF 转 Word 排版还原（分析 / 转换 / 验收）",
    )
    parser.add_argument("--version", action="version", version=f"ruix {VERSION}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor = subparsers.add_parser("doctor", help="检查 Python 依赖与外部工具")
    doctor.set_defaults(func=cmd_doctor)

    analyze = subparsers.add_parser("analyze", help="分析 PDF 结构与排版风险")
    analyze.add_argument("pdf")
    analyze.add_argument("--password")
    analyze.add_argument("-o", "--out", help="输出 JSON 路径")
    analyze.set_defaults(func=cmd_analyze)

    convert = subparsers.add_parser("convert", help="PDF 转换为 DOCX")
    convert.add_argument("pdf")
    convert.add_argument("-o", "--output", required=True, help="输出 DOCX 路径")
    add_pdf_convert_options(convert)
    convert.add_argument("-r", "--report", help="可选：输出转换报告 JSON")
    convert.set_defaults(func=cmd_convert)

    verify_parser = subparsers.add_parser("verify", help="验收 PDF 与 DOCX 的还原度")
    verify_parser.add_argument("pdf")
    verify_parser.add_argument("docx")
    verify_parser.add_argument("--password")
    verify_parser.add_argument("-o", "--report", help="输出验收报告 JSON")
    add_verify_options(verify_parser)
    verify_parser.set_defaults(func=cmd_verify)

    run = subparsers.add_parser("run", help="一键执行分析 + 转换 + 验收")
    run.add_argument("pdf")
    run.add_argument("-o", "--output", required=True, help="输出 DOCX 路径")
    add_pdf_convert_options(run)
    add_verify_options(run)
    run.add_argument("--analysis-out", help="可选：保存分析 JSON")
    run.add_argument("-r", "--report", help="保存完整运行报告 JSON")
    run.set_defaults(func=cmd_run)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except RuixError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"错误：文件不存在：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已取消。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
