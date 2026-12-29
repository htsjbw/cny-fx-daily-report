# CNY FX Daily Report（人民币汇率中间价每日自动简报）

<p align="left">
  <a href="README.md">English</a> | <strong>简体中文</strong>
</p>

[![CI](https://github.com/htsjbw/cny-fx-daily-report/actions/workflows/ci.yml/badge.svg)](https://github.com/htsjbw/cny-fx-daily-report/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)
![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)

全自动、零人工审批的**人民币汇率中间价每日邮件简报系统**。每日从中国人民银行/中国外汇交易中心官方渠道抓取澳元（AUD）、日元（JPY）、美元（USD）、加元（CAD）对人民币官方中间价，生成近 3 个月四宫格走势图，并自动发送标准 `multipart/related` 内嵌图邮件。

![近 3 个月人民币汇率中间价四宫格走势图预览](assets/sample-chart.png)

---

## 核心特性

- **多官方源优先级容错与交叉校验**
  - 按优先级依次查询：**中国货币网（CFETS）→ 中国人民银行中间价公告（PBC）→ 国家外汇管理局（SAFE）**。
  - 自动处理官方单位差异（`100 日元` 报价及 SAFE 全表 100 单位外币报价），动态按表头名解析列序并清洗 HTML 注释与 `&nbsp;`。
- **中国外汇市场交易日历感知**
  - 精准识别周末、法定节假日及**调休补班周末**（银行间外汇市场休市）。
  - 休市日自动引用最近交易日官方报价并标明休市状态；交易日若当日报价尚未公布则自动轮询等待，仍无法核实时发送「无法核实通知」，**绝不将旧报价误标为当日报价**。
- **高压缩四宫格走势图与一致性核验**
  - 基于 `matplotlib` + `Pillow` 生成 2×2 四宫格近 3 个月走势图（48 色量化优化 PNG，仅 ~22 KB），支持 Windows / macOS / Linux 中文字体自动回退。
  - 发信前强制核对图表末日及四币种数值与正文一致；若历史数据异常导致图表未生成，自动降级发出已核实的文字报价日报并附说明。
- **防重复发送 & 收件箱归类校验**
  - 发送前通过 Gmail IMAP 自动定位多语言 `\\Sent` 文件夹（兼容中英文 Gmail 界面），检查当日主题防重（每天至多一封）。
  - 支持两种零人工审批投递方式：
    1. **原生 Gmail SMTP + IMAP**（推荐，直接发出标准 `multipart/related` + `Content-ID: <fx-chart>` 内嵌图，并在发送后自动核实 `INBOX` / `category:primary`）。
    2. **Google Apps Script Web App**（仓库内附完整 [gas/Code.gs](gas/Code.gs) 模板，可选切换）。

---

## 系统架构

```mermaid
flowchart LR
    T["定时触发器<br/>(外部 Cron / 云端定时 / GitHub Actions)"] --> A["send_fx_daily_report.py"]
    A --> S1["中国货币网 JSON/API"]
    A --> S2["人民银行中间价公告"]
    A --> S3["国家外汇管理局查询"]
    S3 --> C["fx_daily_chart.py<br/>(48色量化 PNG)"]
    A --> V["交叉核验 & 交易日历判断"]
    C --> V
    V --> D["Gmail IMAP 查重<br/>+ SMTP multipart/related 发信<br/>+ Primary 收件箱核验"]
    D --> M["收件人邮箱"]
```

---

## 快速开始

### 1. 本地运行与预览（无需配置邮箱）

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v

# Dry-run：拉取最新官方数据、生成走势图并打印邮件预览 JSON（不会发信）
python -X utf8 send_fx_daily_report.py --dry-run --skip-wait
```

### 2. 部署到你自己的 GitHub 仓库（推荐设为 Private）

1. Fork 或克隆本仓库到你的**私有仓库**（防止公开 Actions 日志暴露收件邮箱）。
2. 为你的 Gmail 账号开启两步验证，并在 [Google 应用专用密码](https://myaccount.google.com/apppasswords) 生成一个 16 位应用专用密码。
3. 在仓库 **Settings → Secrets and variables → Actions** 中配置以下 Secrets：

| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `FX_RECIPIENTS` | 必填 | 收件人列表，多个地址用英文逗号分隔，如 `a@example.com,b@example.com` |
| `GMAIL_USER` | 必填（SMTP 方式） | 发件 Gmail 地址 |
| `GMAIL_APP_PASSWORD` | 必填（SMTP 方式） | 16 位 Google 应用专用密码 |
| `FX_SENDER_NAME` | 可选 | 发件人显示名称（默认 `CNY FX Daily Report`） |
| `FX_GAS_WEBHOOK_URL` | 可选（GAS 方式） | 若改用 [gas/Code.gs](gas/Code.gs) 发信，填 Web App URL |
| `FX_WEBHOOK_SECRET` | 可选（GAS 方式） | 与 GAS 脚本属性一致的共享密钥 |

4. 在 GitHub **Actions → Daily CNY FX Report** 点击 **Run workflow**（可先勾选 `test_to_self` 仅发给自己测试）。
5. 定时触发建议：
   - 取消注释 [.github/workflows/fx-daily-report.yml](.github/workflows/fx-daily-report.yml) 中的 `schedule:`；或
   - 使用外部定时服务（如云端定时任务 / `cron-job.org`）在每天北京时间 `09:20` 调用 GitHub `workflow_dispatch` 接口以获得秒级准点触发。

---

## 项目结构

```text
.
├── .github/workflows/
│   ├── ci.yml                     # 单元测试与 dry-run 持续集成
│   └── fx-daily-report.yml        # 每日抓取与发信工作流模板
├── assets/
│   └── sample-chart.png           # 近 3 个月四宫格走势图示例
├── gas/
│   └── Code.gs                    # 可选 Google Apps Script 发信模板
├── tests/
│   └── test_fx_daily_report.py    # 单元测试（多源解析、交易日历、MIME、防重）
├── fx_daily_chart.py              # SAFE 近 3 个月走势图生成脚本
├── send_fx_daily_report.py        # 主程序（抓数、校验、排版、SMTP/IMAP 投递）
├── .env.example                   # 环境变量模板
├── requirements.txt
├── README.md                      # 英文文档
├── README.zh-CN.md                # 简体中文文档
└── LICENSE
```

## 许可协议

本项目采用 [MIT License](LICENSE) 开源。
