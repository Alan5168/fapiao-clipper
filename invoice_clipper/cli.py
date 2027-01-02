#!/usr/bin/env python3
"""
发票夹子 - 主入口
"""
import argparse
import logging
import sys
from pathlib import Path
from datetime import datetime
import yaml

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


def load_config(cfg_path: Path) -> dict:
    if not cfg_path.exists():
        logger.error(f"配置文件不存在: {cfg_path}")
        sys.exit(1)
    with cfg_path.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def cmd_scan(config: dict, since_date: str = None) -> str:
    """扫描所有监控目录和邮箱

    Args:
        since_date: 可选，邮箱日期过滤，格式 YYYY-MM-DD（如 2026-04-01）
    """
    from invoice_clipper.processor import InvoiceProcessor
    from invoice_clipper.email_watcher import fetch_invoice_attachments

    proc = InvoiceProcessor(config)
    total = 0

    # 拉取邮件附件 - 使用配置中的下载目录
    email_cfg = config.get("email", {})
    download_dir = email_cfg.get("download_dir")
    if download_dir:
        inbox_dir = Path(download_dir).expanduser()
    else:
        inbox_dir = Path(config["storage"]["base_dir"]) / "inbox"

    # 转换日期格式：YYYY-MM-DD → DD-Mon-YYYY（IMAP SINCE 格式）
    imap_since = None
    if since_date:
        from datetime import datetime
        dt = datetime.strptime(since_date, "%Y-%m-%d")
        imap_since = dt.strftime("%d-%b-%Y")  # 如 "01-Apr-2026"

    email_files = fetch_invoice_attachments(config, inbox_dir, since_date=imap_since)
    for f in email_files:
        if proc.process_file(f, source="email"):
            total += 1

    # 扫描本地监控目录
    for watch_dir in config.get("watch_dirs", []):
        watch_path = Path(watch_dir).expanduser()
        if watch_path.exists():
            results = proc.process_directory(watch_path, source="dir")
            total += len(results)
        else:
            logger.warning(f"监控目录不存在: {watch_path}")

    return f"✅ 扫描完成，共处理 {total} 张发票"


def cmd_list(config: dict) -> str:
    """列出所有发票"""
    from invoice_clipper.database import query_invoices

    # 查询所有发票
    invoices = query_invoices(
        Path(config["storage"]["db_path"]).expanduser(),
        {"only_included": False}  # 显示所有发票
    )

    if not invoices:
        return "没有发票记录"

    total_amount = sum(i.get("amount_with_tax") or 0 for i in invoices)
    lines = [f"共 {len(invoices)} 张发票，合计 ¥{total_amount:.2f}：\n"]
    for inv in invoices:
        inv_id = inv.get("id")
        date = inv.get("date") or ""
        seller = inv.get("seller") or ""
        buyer = inv.get("buyer") or ""
        amount = inv.get("amount_with_tax") or 0
        status = "❌" if inv.get("excluded") else "✅"
        lines.append(f"  {status} #{inv_id} | {date} | {seller} | {buyer} | ¥{amount:.2f}")

    return "\n".join(lines)


def cmd_query(config: dict, date_from: str = None, date_to: str = None,
              seller: str = None, buyer: str = None) -> str:
    """查询发票"""
    from invoice_clipper.database import query_invoices

    filters = {
        "date_from": date_from,
        "date_to": date_to,
        "seller": seller,
        "buyer": buyer,
    }
    invoices = query_invoices(
        Path(config["storage"]["db_path"]).expanduser(), filters
    )

    if not invoices:
        return "没有找到符合条件的发票"

    total_amount = sum(i.get("amount_with_tax") or 0 for i in invoices)
    lines = [f"共 {len(invoices)} 张发票，合计 ¥{total_amount:.2f}：\n"]
    for inv in invoices:
        inv_id = inv.get("id")
        date = inv.get("date") or ""
        seller_name = inv.get("seller") or ""
        buyer_name = inv.get("buyer") or ""
        amount = inv.get("amount_with_tax") or 0
        status = "❌" if inv.get("excluded") else "✅"
        lines.append(f"  {status} #{inv_id} | {date} | {seller_name} | {buyer_name} | ¥{amount:.2f}")

    return "\n".join(lines)


def cmd_export(config: dict, date_from: str = None, date_to: str = None,
               seller: str = None, buyer: str = None, exclude_ids: list = None,
               fmt: str = "both") -> str:
    """导出发票。缺文件时打印明细并以非零退出码结束。"""
    from invoice_clipper.database import query_invoices
    from invoice_clipper.exporter import (
        export_excel, export_merged_pdf, export_pdf_folder, build_export_label
    )

    # 查询发票
    filters = {
        "date_from": date_from,
        "date_to": date_to,
        "seller": seller,
        "buyer": buyer,
        "exclude_ids": exclude_ids,
    }
    invoices = query_invoices(
        Path(config["storage"]["db_path"]).expanduser(), filters
    )

    if not invoices:
        return "没有找到符合条件的发票"

    # 导出目录
    export_dir = Path.home() / "Documents" / "发票夹子" / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)

    # 生成文件名标签
    label = build_export_label(filters)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    results = []
    missing: list[str] = []
    written = 0
    total_amount = sum(i.get("amount_with_tax") or 0 for i in invoices)

    # 导出 Excel
    if fmt in ["excel", "both"]:
        excel_path = export_dir / f"报销明细_{label}_{timestamp}.xlsx"
        export_excel(invoices, excel_path)
        results.append(f"📊 Excel: {excel_path}")

    # 导出合并 PDF
    if fmt in ["merged_pdf", "both"]:
        pdf_path = export_dir / f"报销发票_{label}_{timestamp}.pdf"
        result = export_merged_pdf(invoices, pdf_path)
        written = result.written
        missing.extend(result.missing)
        if result.path:
            results.append(f"📄 合并PDF: {pdf_path}（写入 {result.written} 张）")

    # 导出文件夹
    if fmt == "folder":
        folder_path = export_dir / f"报销发票_{label}_{timestamp}"
        export_pdf_folder(invoices, folder_path)
        results.append(f"📁 文件夹: {folder_path}")

    if missing:
        lines = [
            f"❌ 导出未完成：期望 {len(invoices)} 张，成功写入 {written} 张，"
            f"缺少 {len(missing)} 个文件",
            "缺失/失败文件：",
            *[f"  - {path}" for path in missing],
            *results,
        ]
        print("\n".join(lines), file=sys.stderr)
        raise SystemExit(1)

    # 汇总
    summary = f"✅ 导出完成！共 {len(invoices)} 张发票，合计 ¥{total_amount:.2f}\n"
    summary += "\n".join(results)
    return summary


def cmd_exclude(config: dict, inv_id: int) -> str:
    """标记发票为不报销"""
    from invoice_clipper.database import update_invoice_status

    update_invoice_status(
        Path(config["storage"]["db_path"]).expanduser(),
        inv_id,
        excluded=True,
    )
    return f"✅ 发票 #{inv_id} 已标记为不报销（原文件保留）"


def cmd_include(config: dict, inv_id: int) -> str:
    """恢复发票为可报销"""
    from invoice_clipper.database import update_invoice_status

    update_invoice_status(
        Path(config["storage"]["db_path"]).expanduser(),
        inv_id,
        excluded=False,
    )
    return f"✅ 发票 #{inv_id} 已恢复为可报销"


def cmd_process(config: dict, file_path: str) -> str:
    """处理单个文件"""
    from invoice_clipper.processor import InvoiceProcessor

    proc = InvoiceProcessor(config)
    result = proc.process_file(Path(file_path))

    if result:
        return f"✅ 处理成功：{result.get('seller')} | ¥{result.get('amount_with_tax', 0):.2f}"
    else:
        return f"❌ 处理失败（可能是重复发票或识别错误）"


def cmd_verify(config: dict, inv_id: int = None) -> str:
    """验真发票"""
    from invoice_clipper.database import query_invoices, update_verification_result
    from invoice_clipper.verifier import verify_invoice

    db_path = Path(config["storage"]["db_path"]).expanduser()

    if inv_id:
        invoices = query_invoices(db_path, {"exclude_ids": [], "only_included": False})
        invoices = [i for i in invoices if i.get("id") == inv_id]
    else:
        # 验真所有未检查的
        invoices = query_invoices(db_path, {"only_included": False})
        invoices = [i for i in invoices if i.get("tax_status") == "unchecked"]

    if not invoices:
        return "没有需要验真的发票"

    results = []
    validity_days = config.get("verification", {}).get(
        "validity_days",
        config.get("validity_days", 365),
    )
    for inv in invoices:
        result = verify_invoice(inv, str(db_path), validity_days)
        update_verification_result(str(db_path), inv["id"], result)
        results.append(f"#{inv.get('id')}: {result.get('tax_status', 'unknown')}")

    return "\n".join(results)


def cmd_problems(config: dict, date_from: str = None, date_to: str = None,
                 export: bool = False) -> str:
    """查看或导出问题发票清单"""
    from invoice_clipper.database import get_problem_invoices
    from invoice_clipper.exporter import export_problem_invoices

    db_path = Path(config["storage"]["db_path"]).expanduser()
    filters = {"date_from": date_from, "date_to": date_to}
    problems = get_problem_invoices(str(db_path), filters)

    if not problems:
        return "✅ 未发现问题发票"

    if export:
        export_dir = Path(config["storage"].get("base_dir", "~/Documents/发票夹子")).expanduser() / "exports"
        res = export_problem_invoices(str(db_path), filters, export_dir)
        return f"⚠️ 发现 {res['count']} 张问题发票（合计 ¥{res['total_amount']:.2f}），已导出: {res['path']}"

    total_amount = sum(i.get("amount_with_tax") or 0 for i in problems)
    lines = [f"⚠️ 共发现 {len(problems)} 张问题发票，合计 ¥{total_amount:.2f}：\n"]
    for inv in problems:
        lines.append(
            f"  #{inv.get('id')} | {inv.get('date') or ''} | "
            f"{inv.get('seller') or ''} | ¥{inv.get('amount_with_tax') or 0:.2f}"
        )
    return "\n".join(lines)


def cmd_case(config: dict, folder: str, purpose: str, title: str, json_out: str | None) -> str:
    """把一批文件编成报销包：只读，不入库、不移动文件。"""
    import json
    from invoice_clipper.case import compile_files

    root = Path(folder).expanduser()
    paths = [p for p in root.iterdir() if p.is_file()] if root.is_dir() else [root]
    report = compile_files(paths, purpose=purpose, buyer_title=title, config=config)
    if json_out:
        Path(json_out).expanduser().write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    s = report["summary"]
    lines = [
        f"报销包：{s['invoices']} 张发票，{s['attachments']} 份附单，合计 ¥{s['total_amount']:.2f}",
        f"通过 {s['passed']}，需人工看 {s['flagged']}（异常率 {s['exception_rate']:.0%}）",
    ]
    for e in report["exceptions"]:
        lines.append(f"  [{e['level']}] {e['code']} {e['filename']}：{e['message']}")
    if report["unassigned_attachments"]:
        lines.append("未挂到发票的附单：" + "、".join(report["unassigned_attachments"]))
    return "\n".join(lines)


def main(config_path: Path | None = None):
    parser = argparse.ArgumentParser(description="发票夹子 - 自动整理发票")
    parser.add_argument("--config", type=Path, default=config_path or Path("config/config.yaml"),
                        help="配置文件路径（命令前指定，默认 config/config.yaml）")
    subparsers = parser.add_subparsers(dest="command", help="命令")

    # scan
    scan_parser = subparsers.add_parser("scan", help="扫描邮箱和监控目录")
    scan_parser.add_argument("--since", help="邮箱扫描起始日期 YYYY-MM-DD（如 2026-04-01）")

    # list
    subparsers.add_parser("list", help="列出所有发票")

    # process
    process_parser = subparsers.add_parser("process", help="处理单个文件")
    process_parser.add_argument("file", help="文件路径")

    # query
    query_parser = subparsers.add_parser("query", help="查询发票")
    query_parser.add_argument("--from", dest="date_from", help="开始日期 YYYY-MM-DD")
    query_parser.add_argument("--to", dest="date_to", help="结束日期 YYYY-MM-DD")
    query_parser.add_argument("--seller", help="销售方名称")
    query_parser.add_argument("--buyer", help="购买方名称")

    # exclude
    exclude_parser = subparsers.add_parser("exclude", help="标记不报销")
    exclude_parser.add_argument("id", type=int, help="发票ID")

    # include
    include_parser = subparsers.add_parser("include", help="恢复报销")
    include_parser.add_argument("id", type=int, help="发票ID")

    # export
    export_parser = subparsers.add_parser("export", help="导出报销")
    export_parser.add_argument("--from", dest="date_from", help="开始日期 YYYY-MM-DD")
    export_parser.add_argument("--to", dest="date_to", help="结束日期 YYYY-MM-DD")
    export_parser.add_argument("--seller", help="销售方名称")
    export_parser.add_argument("--buyer", help="购买方名称")
    export_parser.add_argument("--exclude-ids", help="排除的发票ID，逗号分隔")
    export_parser.add_argument("--format", dest="fmt", default="both",
                               choices=["excel", "merged_pdf", "folder", "both"],
                               help="导出格式")

    # verify
    verify_parser = subparsers.add_parser("verify", help="验真发票")
    verify_parser.add_argument("id", type=int, nargs="?", help="发票ID（可选，不填则验真所有）")

    # problems
    problems_parser = subparsers.add_parser("problems", help="查看或导出问题发票")
    problems_parser.add_argument("--from", dest="date_from", help="开始日期 YYYY-MM-DD")
    problems_parser.add_argument("--to", dest="date_to", help="结束日期 YYYY-MM-DD")
    problems_parser.add_argument("--export", action="store_true", help="导出问题发票 Excel 清单")

    # case
    case_parser = subparsers.add_parser("case", help="把一批文件编成报销包并列出异常（只读）")
    case_parser.add_argument("folder", help="文件夹或单个文件")
    case_parser.add_argument("--purpose", default="", help="一句话事由，如：差旅、布置展厅")
    case_parser.add_argument("--title", default="", help="公司抬头，填了才校验购买方")
    case_parser.add_argument("--json", dest="json_out", help="把完整结果写到这个 JSON 文件")

    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        return
    if args.command == "case":
        cfg_path = args.config.expanduser()
        config = load_config(cfg_path) if cfg_path.exists() else None
        print(cmd_case(config, args.folder, args.purpose, args.title, args.json_out))
        return
    config = load_config(args.config.expanduser())

    if args.command == "scan":
        print(cmd_scan(config, since_date=args.since))
    elif args.command == "list":
        print(cmd_list(config))
    elif args.command == "process":
        print(cmd_process(config, args.file))
    elif args.command == "query":
        print(cmd_query(config, args.date_from, args.date_to, args.seller, args.buyer))
    elif args.command == "exclude":
        print(cmd_exclude(config, args.id))
    elif args.command == "include":
        print(cmd_include(config, args.id))
    elif args.command == "export":
        exclude_ids = None
        if args.exclude_ids:
            exclude_ids = [int(x.strip()) for x in args.exclude_ids.split(",")]
        print(cmd_export(config, args.date_from, args.date_to, args.seller, args.buyer,
                        exclude_ids, args.fmt))
    elif args.command == "verify":
        print(cmd_verify(config, args.id))
    elif args.command == "problems":
        print(cmd_problems(config, date_from=args.date_from, date_to=args.date_to, export=args.export))


if __name__ == "__main__":
    main()
