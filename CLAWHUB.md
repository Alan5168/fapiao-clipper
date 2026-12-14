# ClawHub 发布配置

## 项目信息

- **Name**: fapiao-clipper
- **Display Name**: 发票夹子
- **Version**: 2.1.0
- **Description**: 中国发票专用 · 云端优先识别 · 数字票本地秒出 · 3 分钟上手
- **Author**: Alan Li
- **License**: MIT
- **Homepage**: https://github.com/Alan5168/fapiao-clipper
- **ClawHub**: https://clawhub.ai/skills/fapiao-clipper

## 标签

- 财务
- 发票
- 报销
- 中国
- OCR
- 云端 API
- OpenAI-compatible
- 效率工具

## 依赖

- Python 3.10+
- PyMuPDF / pdfplumber / easyofd
- httpx（调用 OpenAI-compatible 视觉 API）
- 可选：本机 MLX OpenAI-compatible OCR 服务
- Streamlit（Web UI）
- pandas / openpyxl / SQLite

## 安装命令

```bash
npx clawhub@latest install fapiao-clipper
```

或手动安装：

```bash
git clone https://github.com/Alan5168/fapiao-clipper.git
cd fapiao-clipper
pip install -e .
cp config/config.example.yaml config/config.yaml
```

## 快速开始

```bash
python3 setup_config.py          # 默认引导火山引擎 / 硅基流动
python3 main.py scan
python3 main.py export --format both
```

API Key 也可用环境变量：`FAPIAO_OCR_API_KEY` / `ARK_API_KEY` / `VOLCENGINE_API_KEY` / `SILICONFLOW_API_KEY`。

## 功能特性

- 📧 自动收票：邮箱扫描 + 附件/链接下载
- ☁️ 云端优先视觉：火山引擎方舟 / 硅基流动 / 任意 OpenAI 兼容网关
- 📄 数字 PDF + OFD 本地文本解析（零 API）
- 🖥️ 可选本机 MLX 离线兜底（非默认）
- 📊 一键导出：Excel + 合并 PDF + 问题发票清单（`problems --export`）
- ✅ 财务风控验真（含个人抬头差旅/交通例外与境外小票回国报销合规包）
- 🌐 本地 Streamlit Web UI + 云端无状态 FastAPI / MCP Server（`cloud_app`）

## 版本历史

- v2.1.0：新增云端无状态 Web/API/MCP（`/llms.txt`、`/openapi.json`、`/mcp`、HTTP 402）、境外小票 28 号公告合规包、A4 二合一/四合一拼版及安全/解析架构加固。
- v2.0.1：修复数字发票金额、粘连购销方、单页 OFD 左右列匹配和安装命令入口。
- v2.0.0 (2026-07-25): **大版本** — 云端优先；OFD 原生 XML；统一 OpenAI-compatible 引擎；Ollama 默认路径退役；文档/向导对齐
- v1.5.2 (2026-04-07): 发票内容验证 + OFD 中文路径 + PDF 散列字符修复等
- v1.4.x: Web UI 与风控可视化
- v1.3.0: 简化架构
- v1.2.0: OpenDataLoader
- v1.1.0: 多级降级
- v1.0.0: 初始版本

## 相关链接

- GitHub: https://github.com/Alan5168/fapiao-clipper
- ClawHub: https://clawhub.ai/skills/fapiao-clipper
- 问题反馈: https://github.com/Alan5168/fapiao-clipper/issues

## 许可证

MIT License - 详见 [LICENSE](LICENSE) 文件。
