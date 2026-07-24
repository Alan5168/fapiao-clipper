#!/usr/bin/env python3
"""
发票夹子 · 交互式配置向导 (v2.0)
运行方式：python3 setup_config.py

v2.0：默认引导云端 OpenAI-compatible API（火山引擎 / 硅基流动等）。
本地大模型对机器要求高，仅作为可选离线路径。
"""
import sys
from pathlib import Path

CONFIG_DIR = Path(__file__).parent.resolve() / "config"


def ask(question, default="", options=None):
    prompt = question
    if options:
        prompt += f" ({'/'.join(options)})"
    if default:
        prompt += f" [默认: {default}]"
    prompt += ": "
    try:
        answer = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print("\n配置取消。")
        sys.exit(0)
    if not answer and default:
        return default
    if options and answer not in options:
        print(f"  -> 使用默认值: {default}")
        return default
    return answer


def ask_yesno(question, default="n"):
    return ask(question, default, ["y", "n"]).lower() == "y"


def main():
    print()
    print("=" * 60)
    print("  发票夹子 v2.0 · 首次配置向导")
    print("=" * 60)
    print()
    print("  说明：数字 PDF / OFD 始终本地解析（零费用）。")
    print("  扫描件/图片才走视觉模型。默认推荐云端 API：")
    print("  本地跑大模型对机器要求高，云上免费额度通常已够用")
    print("  （例如火山引擎方舟常见每日大量免费 token）。")

    print("\n─── 发票存放目录 ───")
    default_dir = str(Path.home() / "Documents" / "发票夹子")
    inv_dir = ask("发票存放目录（绝对路径）", default_dir)
    inv_dir = str(Path(inv_dir).expanduser().resolve())
    print(f"  -> {inv_dir}")

    print("\n─── 本地监控目录 ───")
    default_watch_dir = str(Path.home() / "Desktop" / "待处理发票")
    watch_dir = ask("发票监控目录（绝对路径）", default_watch_dir)
    watch_dir = str(Path(watch_dir).expanduser().resolve())
    print(f"  -> {watch_dir}")

    print()
    print("─── 扫描件视觉引擎（云端优先）───")
    print()
    print("  [1] 火山引擎方舟 Ark（推荐，OpenAI 兼容，免费额度通常够用）")
    print("  [2] 硅基流动 SiliconFlow（OpenAI 兼容）")
    print("  [3] 自定义 OpenAI 兼容端点")
    print("  [4] 本机 MLX（可选离线；需自备服务，机器要求较高）")
    print()
    choice = ask("选择引擎", default="1", options=["1", "2", "3", "4"])

    print("\n─── 邮件监控（可选）───")
    enable_email = ask_yesno("是否监控邮箱发票?", default="n")
    email_block = ""
    if enable_email:
        imap = ask(
            "IMAP 服务器",
            default="imap.mail.me.com",
            options=["imap.mail.me.com", "imap.qq.com", "imap.163.com"],
        )
        user = ask("邮箱地址")
        pw = ask("App专用密码（在 appleid.apple.com 生成）")
        link = ask_yesno("自动下载邮件中的发票链接?", default="y")
        email_block = (
            "email:\n"
            "  enabled: true\n"
            "  imap_server: " + imap + "\n"
            "  imap_port: 993\n"
            '  username: "' + user + '"\n'
            '  password: "' + pw + '"\n'
            "  folder: INBOX\n"
            "  download_dir: " + inv_dir + "/inbox\n"
            "  auto_follow_links: " + ("true" if link else "false") + "\n"
            "  trusted_link_domains:\n"
            "    - verify.tax\n"
            "    - inv.verify\n"
            "    - fpcy.cn\n"
            "    - tax.natappvirtual.cn"
        )

    enable_bl = ask_yesno("启用失信主体黑名单（每月同步一次）?", default="y")
    enable_mlx_fb = False

    lines = [
        "# ============================================================",
        "# 发票夹子 v2.0 · 配置文件（由 setup_config.py 自动生成）",
        "# 数字 PDF / OFD = 本地解析；扫描件默认云端视觉 API",
        "# ============================================================",
        "",
        "storage:",
        "  base_dir: " + inv_dir,
        "  db_path: " + inv_dir + "/invoices.db",
        "",
    ]

    if choice == "1":
        print()
        print("  控制台创建 Ark API Key + 视觉模型/接入点后粘贴。")
        print("  也可稍后用环境变量 ARK_API_KEY / VOLCENGINE_API_KEY / FAPIAO_OCR_API_KEY。")
        api_key = ask("火山引擎 Ark API Key", default="")
        model = ask("视觉模型名或接入点 ID", default="doubao-seed-1.6-vision")
        enable_mlx_fb = ask_yesno("同时启用本机 MLX 作为离线 fallback?", default="n")
        lines += [
            "# 识别：PDF/OFD 本地 → 云端视觉（火山引擎方舟）",
            "ocr:",
            "  provider: openai_compatible",
            "  openai_compatible:",
            '    api_key: "' + (api_key or "YOUR_ARK_API_KEY") + '"',
            "    base_url: https://ark.cn-beijing.volces.com/api/v3",
            '    vision_model: "' + model + '"',
            "    timeout: 120",
            "  volcengine:",
            '    api_key: "' + (api_key or "YOUR_ARK_API_KEY") + '"',
            "    base_url: https://ark.cn-beijing.volces.com/api/v3",
            '    vision_model: "' + model + '"',
            "  mlx:",
            "    ocr_base_url: http://127.0.0.1:8083/v1",
            "    ocr_model: numind/NuExtract3-mlx-mxfp8",
        ]
        if enable_mlx_fb:
            lines += ["  fallbacks:", "    - mlx"]
        hint = "  确认已配置 API Key 后: python3 main.py scan"

    elif choice == "2":
        api_key = ask("硅基流动 API Key", default="")
        enable_mlx_fb = ask_yesno("同时启用本机 MLX 作为离线 fallback?", default="n")
        lines += [
            "ocr:",
            "  provider: siliconflow",
            "  siliconflow:",
            '    api_key: "' + (api_key or "YOUR_SILICONFLOW_API_KEY") + '"',
            "    base_url: https://api.siliconflow.cn/v1",
            "    vision_model: Pro/PaddleOCR-VL-1.5",
            "  openai_compatible:",
            '    api_key: "' + (api_key or "YOUR_SILICONFLOW_API_KEY") + '"',
            "    base_url: https://api.siliconflow.cn/v1",
            "    vision_model: Pro/PaddleOCR-VL-1.5",
            "  mlx:",
            "    ocr_base_url: http://127.0.0.1:8083/v1",
            "    ocr_model: numind/NuExtract3-mlx-mxfp8",
        ]
        if enable_mlx_fb:
            lines += ["  fallbacks:", "    - mlx"]
        hint = "  运行: python3 main.py scan"

    elif choice == "3":
        base_url = ask("OpenAI 兼容 base_url", default="https://api.openai.com/v1")
        api_key = ask("API Key", default="")
        model = ask("vision_model", default="gpt-4o-mini")
        lines += [
            "ocr:",
            "  provider: openai_compatible",
            "  openai_compatible:",
            '    api_key: "' + (api_key or "YOUR_API_KEY") + '"',
            "    base_url: " + base_url,
            '    vision_model: "' + model + '"',
            "    timeout: 120",
        ]
        hint = "  运行: python3 main.py scan"

    elif choice == "4":
        print()
        print("  注意：本地大模型对内存/算力要求较高，且需自行维护 MLX 服务。")
        print("  若只是个人报销整理，更推荐选项 [1]/[2] 云端免费额度。")
        base_url = ask("MLX OpenAI-compatible base_url", default="http://127.0.0.1:8083/v1")
        model = ask("OCR 模型名", default="numind/NuExtract3-mlx-mxfp8")
        lines += [
            "# 离线路径：仅在本机 MLX 服务在线时可用",
            "ocr:",
            "  provider: mlx",
            "  mlx:",
            "    ocr_base_url: " + base_url,
            "    ocr_model: " + model,
            "    timeout: 300",
        ]
        hint = "  确认 MLX 服务已运行后: python3 main.py scan"

    else:
        lines += [
            "ocr:",
            "  provider: openai_compatible",
            "  openai_compatible:",
            '    api_key: "YOUR_ARK_API_KEY"',
            "    base_url: https://ark.cn-beijing.volces.com/api/v3",
            '    vision_model: "doubao-seed-1.6-vision"',
        ]
        hint = "  稍后编辑 config/config.yaml"

    lines += [
        "",
        "watch_dirs:",
        "  - " + watch_dir,
    ]

    if email_block:
        lines += ["", email_block]

    lines += [
        "",
        "verification:",
        "  validity_days: 365",
        "  personal_exceptions:",
        "    - 差旅",
        "    - 交通",
        "    - 住宿",
        "    - 通讯",
        "    - 出行",
        "",
        "# 失信黑名单已启用" if enable_bl else "# 失信黑名单未启用",
    ]

    CONFIG_DIR.mkdir(exist_ok=True)
    config_file = CONFIG_DIR / "config.yaml"
    config_file.write_text("\n".join(lines), encoding="utf-8")

    print()
    print("=" * 60)
    print(f"  配置完成: {config_file}")
    print()
    print("  下一步:")
    print("  " + hint.replace("\n", "\n  "))
    print("=" * 60)


if __name__ == "__main__":
    main()
