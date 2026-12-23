---
name: fapiao-clipper
description: >
  发票夹子 v2.1.0 — 中国发票自动识别与报销管理。
  识别链：PyMuPDF 文本 → OFD 原生 XML → 云端 OpenAI-compatible 视觉（默认，火山引擎/硅基流动等）
  → 可选本机 MLX OCR 兜底。本地大模型不再作为默认路径（机器要求高；云上免费额度通常够用）。
  功能：风控验真 + 一键导出 Excel + 合并 PDF + Streamlit Web UI。
version: 2.1.0
metadata:
  openclaw:
    emoji: "🧾"
    homepage: https://github.com/Alan5168/fapiao-clipper
    requires:
      bins: [python3]
    always: false
---

# 发票夹子 (Invoice Clipper) v2.1.0

纯 Python CLI + 可选 Web UI。OpenClaw / Claude Code / 其它 Agent 平台均可调用。

## 设计理念（v2.0）

```
发票 → 文件夹 / 邮箱
      ↓
PDF 文本 或 OFD XML（本地，零 API）
      ↓ 读不出 / 扫描件
云端 OpenAI-compatible 视觉 API（默认推荐）
      ↓ 可选
本机 MLX OCR（离线兜底，需自备服务）
      ↓
SQLite → Agent 直接查库 / 导出报销包
```

**为什么默认云端？**  
本地 VL/大模型吃内存、要常驻服务；火山引擎方舟等常见有每日大量免费 token，个人发票 OCR+整理通常够用。数字票仍本地解析。

## 识别链

| 级别 | 引擎 | 触发 | 说明 |
|------|------|------|------|
| 1 | PyMuPDF / pdfplumber | 可搜索 PDF | 毫秒级 |
| 1.5 | OFD 原生 XML | `.ofd` | 不依赖渲染/OCR |
| 2 | 云端视觉（默认） | 扫描件/低置信度 | Ark / SiliconFlow / 自定义 |
| 3 | MLX（可选） | `provider=mlx` 或 fallbacks | 离线 |

## 命令

```bash
python3 main.py scan
python3 main.py list
python3 main.py export --from 2026-03-01 --to 2026-03-31 --format both
python3 main.py verify
python3 main.py problems
python3 main.py problems --export
python3 main.py exclude <ID>
```

云端无状态 API / MCP（Phase 1，可选）：`pip install -e ".[cloud]"` 后运行 `uvicorn cloud_app.main:app --no-proxy-headers --port 8000`，即暴露 `/fapiao`、`/llms.txt`、`/openapi.json` 与 `POST /mcp`。反代部署的可信代理配置见 README「云端无状态 API + MCP 服务」。

OpenClaw skill 场景下可用：

```bash
{baseDir}/.venv/bin/python3 {baseDir}/main.py scan
```

首次配置：

```bash
python3 setup_config.py
# 或
cp config/config.example.yaml config/config.yaml
```

云端 Key 环境变量：`FAPIAO_OCR_API_KEY` / `ARK_API_KEY` / `VOLCENGINE_API_KEY` / `SILICONFLOW_API_KEY`。

数据库默认：`~/Documents/发票夹子/invoices.db`。

## Agent 意图

| 用户说 | 命令 |
|--------|------|
| 扫描发票 / 整理邮箱 | `scan` |
| 本月发票 / 列表 | `list` |
| 导出报销 | `export --from ... --to ... --format both` |
| 不要报销 #3 | `exclude 3` |

## 注意

- 原文件不删，`exclude` 仅标记
- 有效期默认 365 天
- 不要把 `config.yaml` / API Key 提交到 git
- Ollama 默认路径已退役；要本地模型请用 MLX 或自建 OpenAI 兼容端点
