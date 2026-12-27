# 发票夹子 v2.1.0 🧾

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/) [![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE) [![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey.svg)]() [![GitHub Stars](https://img.shields.io/github/stars/Alan5168/fapiao-clipper?style=social)](https://github.com/Alan5168/fapiao-clipper/stargazers) [![ClawHub](https://img.shields.io/badge/ClawHub-install-green.svg)](https://clawhub.ai/skills/fapiao-clipper)

> 中国发票专用 · **云端优先**识别 · 数字票本地秒出 · 3 分钟上手 · [English README](./README.en.md)

[快速开始](#快速开始) · [功能特性](#功能特性) · [使用示例](#使用示例) · [架构说明](#架构说明)

---

## 痛点解决 💡

| 场景 | 传统方式 | 发票夹子 |
|------|---------|---------|
| 收票 | 手动下载邮箱附件 | 📧 自动扫描下载 |
| 识别 | 手工录入 / 重型本地大模型 | ☁️ 云端视觉 API（免费额度优先）+ 数字票本地解析 |
| 整理 | Excel 手工统计 | 📊 自动分类 + 一键导出 |
| 验真 | 税局网站逐张查 | ✅ 自动验真 + 风险预警 |

### 为什么 v2.0 默认不再推「本机大模型」？

本地跑 Qwen-VL / 大参数 OCR 对内存和运维要求都不低。对个人报销量来说：

- **火山引擎方舟**等平台常见有 **每日大量免费 token**（量级可到百万～千万级，以官网活动为准），足够发票 OCR、字段整理、简单分析；
- **硅基流动**等 OpenAI 兼容网关也有新人额度；
- **数字 PDF / OFD** 仍 100% 本地文本解析（零费用、可选择不上传）；
- 只有扫描件/图片才调用视觉 API。

本机 MLX 仍保留为**可选离线兜底**，不是默认安装路径。

---

## 快速开始 🚀（3 分钟）

### 1. 安装（30 秒）

**下一版最低要求 Python 3.11**，已发布版本的要求不变。安装前用 `python3 --version` 确认版本。
如果仍在使用 Python 3.10，请先安装 3.11 或更高版本，退出旧环境，在项目目录新建虚拟环境（例如 `python3.12 -m venv .venv312`），再运行 `source .venv312/bin/activate` 和 `python -m pip install -e .`。暂时无法升级时可继续使用原发行版。

**方式一：一键安装（推荐）**  
如果你使用 [OpenClaw](https://openclaw.ai)，一行命令搞定：
```bash
npx clawhub@latest install fapiao-clipper
```
👉 https://clawhub.ai/skills/fapiao-clipper

**方式二：GitHub 手动安装**
```bash
git clone https://github.com/Alan5168/fapiao-clipper.git
cd fapiao-clipper
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
```

### 2. 配置（1 分钟）

```bash
# 交互向导（推荐）
python3 setup_config.py

# 或手动：
cp config/config.example.yaml config/config.yaml
# 编辑 config.yaml：填入云端 API Key（火山引擎 Ark / 硅基流动等）
```

**环境变量（可代替写入 yaml）：**

| 变量 | 用途 |
|------|------|
| `FAPIAO_OCR_API_KEY` | 通用 OCR Key（优先） |
| `ARK_API_KEY` / `VOLCENGINE_API_KEY` | 火山引擎方舟 |
| `SILICONFLOW_API_KEY` | 硅基流动 |
| `OPENAI_API_KEY` | 其他 OpenAI 兼容端点 |

### 3. 运行（1 分钟）

```bash
python3 main.py scan   # 扫描邮箱和本地目录
python3 main.py list   # 查看已识别发票
python3 main.py export --format both  # 导出报销 Excel + 合并 PDF
```

通过 `pip install -e .` 安装后也可以从项目目录运行 `fapiao list`。在其他目录运行时可指定配置文件，例如 `fapiao --config /path/to/config.yaml list`。

🎉 完成！文件在 `~/Documents/发票夹子/exports/`，直接发给财务。

### 4. Web UI 界面（可选，推荐）

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e .
cp config/config.example.yaml config/config.yaml
streamlit run app.py
```

浏览器打开 http://localhost:8501

> ⚠️ 必须先 `pip install -e .`，否则 Streamlit 无法导入 `invoice_clipper`。  
> 💡 局域网外访问：Tailscale / frp（见下文「远程访问」）。

**功能说明**：
- **📤 扫描发票**：拖拽上传 PDF/图片，实时显示识别结果
- **📋 发票列表**：表格展示，状态筛选与批量操作
- **🔍 查询筛选**：日期 / 销售方 / 购买方
- **📥 导出报销**：Excel 明细 + PDF 报销包

![Web UI 界面预览](./docs/web-ui-preview.png)
*上图：发票列表页面*

---

### 🌐 远程访问（局域网外）

Web UI 默认只在 `localhost:8501`。公司 WiFi / 手机热点下可用：

#### 方式一：Tailscale（推荐，免费）

1. 安装 [Tailscale](https://tailscale.com/download)（Mac / 手机同一账号）
2. 访问：`http://<你的Tailscale IP>:8501`

#### 方式二：frp 内网穿透

```ini
[streamlit]
type = tcp
local_ip = 127.0.0.1
local_port = 8501
remote_port = 18501
```

---

## 功能特性 ✨

### 🧠 智能识别（云端优先）

| 级别 | 引擎 | 何时触发 | 费用/隐私 |
|------|------|----------|-----------|
| 1 | PyMuPDF / pdfplumber 文本 | 可搜索 PDF | 本地，零费用 |
| 1.5 | OFD 原生 XML | `.ofd` | 本地，零费用，绕过缺中文字体 |
| 2 | **OpenAI 兼容云端视觉**（默认） | 扫描件/图片或文本置信度不足 | 走你的 Ark/硅基等额度 |
| 3 | MLX 本地 OCR（可选） | `provider: mlx` 或 `fallbacks: [mlx]` | 完全离线，需自备服务 |
| L0 | 发票二维码（可选，`qr_first: true`） | PDF/图片上的二维码 | 本地，约 1 ms；核对号码/日期/金额，识别链失败时用二维码兜底关键字段 |

```yaml
ocr:
  provider: openai_compatible   # 推荐默认
  openai_compatible:
    api_key: "YOUR_ARK_API_KEY"  # 或用环境变量
    base_url: https://ark.cn-beijing.volces.com/api/v3
    vision_model: "doubao-seed-1.6-vision"  # 以控制台接入点为准
  # fallbacks: [mlx]            # 可选：云挂了再试本机
  # qr_first: true              # 可选：读发票二维码核对关键字段（云端用环境变量 FAPIAO_QR_FIRST=1）
```

> 二维码与识别结果不一致时给出 `QR_TEXT_MISMATCH` 警告；只有二维码能读时，结果的 `engine` 为 `qr`，只含号码/日期/金额，没有购销方。

> 🔒 **隐私分层**：电子票（PDF 文本层 / OFD XML）可全程本地；只有需要「看图」时才上传渲染页到你配置的云端。  
> 完全不想上云：设 `provider: mlx` 并自备本机 OCR 服务。

### 📧 自动收票

- IMAP 邮箱附件扫描
- 邮件正文发票链接抓取
- 本地目录监控入库

### 🔍 智能验真（财务风控）

对接国税查验相关能力 + 本地规则，覆盖真伪、作废/红冲、超期、重复报销、销售方风险、金额阈值、税率异常、抵扣检查等。

### 📊 一键导出

```bash
python3 main.py export --format both
```

- `报销明细_YYYYMMDD.xlsx`
- `报销发票_YYYYMMDD.pdf`（合并包）

---

## 使用示例 💻

```bash
python3 main.py scan
python3 main.py list
python3 main.py export --from 2026-03-01 --to 2026-03-31 --format both
python3 main.py verify
python3 main.py problems
python3 main.py problems --export
python3 main.py exclude 123
```

### 报销包：一批文件 + 一句事由 → 只看异常

```bash
fapiao case ~/Desktop/本次报销 --purpose "出差上海" --title "某某科技有限公司" --json pack.json
```

只读：不入库、不移动文件。发票、付款截图、行程单一起放进去；非发票文件会作为附单保留。输出每张票的费用类别，以及需要人工看的异常：`DUP_KEY`（同一张票）、`ITEM_PURPOSE_MISMATCH`（品名与事由不符）、`QR_TEXT_MISMATCH`（二维码与票面不一致）、`TITLE_UNKNOWN`（抬头不对）、`MISSING_PROOF`（交通缺行程单、住宿缺水单）。规则见 [RULES.md](RULES.md)。MCP 同名工具为 `compile_reimbursement_pack`（免费，输入 parse_invoice 的结果）。

### 5. 云端无状态 API + MCP 服务（Phase 1）

```bash
pip install -e ".[cloud]"
uvicorn cloud_app.main:app --no-proxy-headers --host 127.0.0.1 --port 8000
```

匿名额度默认使用实际连接地址。反向代理部署时，先核验应用收到的实际代理地址，然后将 `FAPIAO_TRUSTED_PROXIES` 设为专用的 IP/CIDR 逗号列表（IPv4/IPv6 均可）；不要信任整个公网或共享客户端网络。可信代理必须覆盖或正确追加 `X-Forwarded-For`，并规范为单个字段。未配置时不会使用代理头，代理后的客户端可能共用额度；无效转发链回退到连接地址。请保留 `--no-proxy-headers`（镜像默认已设），避免 Uvicorn 先改写连接地址、应用再作第二次判断。

提供免登录 Web 工具台（`/fapiao`）、`/llms.txt`、`/openapi.json`、远程 Streamable HTTP MCP（`POST /mcp`）以及海外小票回国报销合规包（`/api/v1/fapiao/crossborder-pack`）。

---

## 架构说明 🏗️

```
邮箱 / 目录 / 拖入
        │
        ▼
  PDF·OFD·图片入库
        │
        ▼
  ┌─────────────────────────┐
  │ 第1级  PyMuPDF 文本      │  数字 PDF
  │ 第1.5  OFD 原生 XML      │  电子 OFD
  │ 第2级  云端视觉 API      │  扫描件（默认）
  │ 第3级  本机 MLX（可选）  │  离线兜底
  └───────────┬─────────────┘
              ▼
     字段标准化 / 风控 / SQLite
              ▼
        Excel + 合并 PDF
```

---

## 技术栈 🛠️

- **PDF / OFD**：PyMuPDF、pdfplumber、easyofd、原生 OFD XML
- **视觉识别（默认）**：任意 OpenAI-compatible 多模态 API（火山引擎方舟 / 硅基流动 / 自定义）
- **视觉识别（可选）**：本机 MLX OpenAI-compatible OCR
- **Web UI**：Streamlit
- **存储**：SQLite

---

## 隐私与安全 🔒

- ✅ 配置与数据库仅存本机（`config/config.yaml` 已 gitignore）
- ✅ 数字 PDF / OFD 默认可完全本地识别
- ✅ API Key 支持环境变量，勿提交仓库
- ⚠️ 选择云端视觉时，扫描件渲染图会发送到你配置的服务商——请阅读其隐私条款
- ✅ 可选 `provider: mlx` 实现扫描件也离线

---

## 开源协议 📄

MIT License — 见 [LICENSE](./LICENSE)。

---

## 🦞 ClawHub 一键安装

```bash
npx clawhub@latest install fapiao-clipper
```

👉 https://clawhub.ai/skills/fapiao-clipper

---

## 📝 更新日志

### v2.1.0

- 新增云端无状态 Web 门户 + Agent-Native REST API / Streamable HTTP MCP（`/llms.txt`、`/openapi.json`、`/mcp`、HTTP 402 按次额度与双通道计费沙盒）。
- 新增海外小票回国报销合规包（国家税务总局公告2018年第28号第十一条中文翻译单与 5 项证据链核对表）。
- 新增 A4 二合一/四合一拼版打印（`export_a4_nup_pdf`）、上传魔数头+ZIP 炸弹校验与 SSRF 守卫、购销方税号提取与多页 PDF 视觉识别；修复 `blacklist`、`email_watcher`、`verifier` 个人抬头与 `problems` CLI 命令。

### v2.0.1

- 优先读取带标签的票面金额，并在无明确标签时核对不含税金额、税额和价税合计，减少备注金额误入合计。
- 按数电票列顺序拆分粘连的购销方名称。单页 OFD 可根据模板坐标匹配左右列。
- 修复安装后的 `fapiao` 命令入口，增加数字票回归测试。

### v2.0.0 (2026-07-25)

**大版本：云端优先 + 本地演进合并发布**

- 🎯 **产品默认**：扫描件视觉识别改为 **OpenAI-compatible 云端优先**（火山引擎方舟 / 硅基流动 / 自定义网关）
- 📝 明确注释与文档：本地大模型对机器要求高，个人报销优先用云上免费/低成本额度
- 🆕 统一引擎 `OpenAICompatibleVisionEngine`（一份实现覆盖多云 + 本地 OpenAI 兼容端点）
- 🆕 配置：`ocr.openai_compatible` / `volcengine` / `siliconflow`，API Key 支持多环境变量
- 🆕 `ocr.fallbacks: [mlx]`：云端失败时可选本机 MLX
- ✨ **OFD 原生 XML 提取**（绕过 Mac 缺中文字体豆腐块，不依赖 OCR）
- ✨ PDF 文本层增强（pdfplumber、跨行/散列字符等修复，沿用本地长期维护）
- ♻️ Ollama / Qwen3-VL 本地默认路径退役（仍可自建 OpenAI 兼容端点接入）
- 📚 README / SKILL / setup 向导 / 示例配置全面对齐 v2.0

### v1.5.x (2026-04)

- 发票内容验证、Web UI 风控可视化、OFD 中文路径、DPI/超时等

### 更早

- v1.4 Web UI · v1.3 简化架构 · v1.2 OpenDataLoader · v1.1 多级降级 · v1.0 首发

---

<p align="center">
  <b>发票夹子 · 让报销不再头疼 🧾✨</b>
</p>

<p align="center">
  Made with ❤️ by Alan Li | 中国自由职业者 & 小微企业财务效率工具
</p>

<p align="center">
  <a href="https://github.com/Alan5168/fapiao-clipper">GitHub</a> ·
  <a href="https://clawhub.ai/skills/fapiao-clipper">ClawHub</a>
</p>
