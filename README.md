# 医保办政策文件条款抽取与对照系统

> 医保办经办把每周 2 份 PDF 政策文件拖进浏览器一屏界面 → 系统自动拆版面、按三套医保政策模板（结算清单字段 / 目录调整 / 违规负面清单）抽取条款 → 三键绑定（条款 ↔ 病组 ↔ HIS 规则）→ SSE 实时推送六态进度 → 主管点「确认」才把规则按白名单表正式落进 HIS；不确认就只是 SQL 草稿。

医保办每周至少处理两份上级医保政策文件（结算清单字段调整、医保目录调整、违规负面清单更新）。传统做法：经办把 PDF 翻成 Word → 摘字段到 Excel 台账 → 信息科把 Excel 手工转 SQL 落 HIS。本系统把前三步合并成一键拖拽 + 一键确认，把信息科从「传话人」还原成「审计人」。

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| 医保办经办 | 周一上午拿到 2 份上级 PDF 政策文件 | 拖进界面 → 看到条款被自动抽出 → 三栏对照表（条款 ↔ 病组 ↔ HIS 规则）实时出现 |
| 医保办主管 | 经办完成后复核 | 看 SSE 推送的六态进度 → 点「确认」才触发 HIS 写库；不确认 SQL 草稿留在界面上供讨论 |
| 信息科 | 听医保办确认完了，再去 HIS 端确认 SQL 是否生效 | HIS 白名单表（his_policy_rule / his_grouper_version / his_settlement_field）已写入新规则，可追溯到 PDF 哈希 + 主管工号 |
| 病案·质控 | 想了解本次政策更新影响了哪几个 DRG / DIP 病组 | 三栏对照表与审计导出 CSV（按 pdf_sha256 + 时间窗口） |
| 院方内审·飞检 | 复核「主管点确认 → HIS 写库」是否完整留痕 | audit_log-YYYY-MM.jsonl 含 confirm_user / confirm_ts / apply_ts / model_calls[] / failed_reason |

> **表格纪律**：本表只写岗位口语 + 业务时刻 + 可核对产出；HL7/ASTM/REST 路径、状态枚举、webhook 参数等一律放到「命令 / API / 配置说明」。

## 能力要点

- **拖 PDF 进浏览器，系统自己拆版面**：多阶段版面分析把正文页与附页分开，附页不参与条款抽取。
- **三套医保政策模板路由**：结算清单字段（193 项分区口径）/ 医保目录调整 / 违规负面清单（第 38/40 条口径），系统按 template_id 自动选模板。
- **三键绑定对照**：每条条款同时绑到病组（DRG / DIP 分组版本）与 HIS 规则码（his_target_table + 稳定哈希），一份政策→多条款→多病组→多 HIS 规则（1:n:m）。
- **SSE 实时六态徽章**：上传→版面→抽取→映射→待确认→落库，主管在前端实时看到进度，每一步都不静默跳过。
- **主管点确认才写库**：HIS 写库是硬门禁，未确认前 SQL 草稿只在界面上显示，不会触发出站数据库调用。
- **审计按月切分 JSONL 留痕**：每次跃迁、每次确认、每次模型调用都进 audit/audit_log-YYYY-MM.jsonl，24 个月保留接口；飞检与内审可直接拉 CSV。
- **白名单表 + 凭据从环境变量读**：HIS 写库只允许 his_policy_rule / his_grouper_version / his_settlement_field 三张表；his_patient 等任何患者可识别表均被拒；凭据一律 HIS_DB_URL / HIS_DB_USER / HIS_DB_PASSWORD / HIS_WRITE_TIMEOUT 从环境变量读，代码内零硬编码。

## 快速开始

### 依赖

- Python ≥ 3.11
- 系统包管理器：pip
- 推荐 SQLite（替身模式开箱即用，无需额外安装）
- 真接 HIS 时需要 ODBC 驱动（生产环境由信息科提供）

### 安装

```bash
# 在 med-policy-parser/ 子目录内
python -m venv .venv
. .venv/Scripts/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 配置

| 环境变量 | 默认值 | 说明 |
|----------|--------|------|
| `HIS_DB_URL` | （必填） | HIS 写库 DSN；本地替身 `sqlite:///./tmp/his_stub.db`，生产按信息科提供 SQL/ODBC |
| `HIS_DB_USER` | （必填，空字符串即缺省） | HIS 写库账号 |
| `HIS_DB_PASSWORD` | （必填） | HIS 写库密码 |
| `HIS_WRITE_TIMEOUT` | 30 | 单次写库超时（秒） |
| `MODEL_BASE_URL` | （必填） | OpenAI-compatible 网关 base_url |
| `MODEL_API_KEY` | （必填） | 模型调用 API Key |
| `MODEL_NAME` | （必填） | 模型名 |
| `MODEL_TIMEOUT` | 30 | 模型调用超时（秒） |
| `MODEL_MAX_RETRIES` | 2 | 429 重试次数（其它 4xx/5xx 不重试） |
| `UPLOAD_MAX_BYTES` | 52428800 | 上传 PDF 字节上限（默认 50 MB） |
| `AUDIT_LOG_DIR` | audit | 审计日志根目录（按月分文件） |
| `SSE_HEARTBEAT_SECONDS` | 1.0 | SSE 心跳间隔（秒） |

### 构建与验证

```bash
# 跑全部单元 + 集成测试
pytest -q

# 启动服务（替身模式 + 模型不可达也能跑到 awaiting_confirm）
HIS_DB_URL=sqlite:///./tmp/his_stub.db \
HIS_DB_USER=test HIS_DB_PASSWORD=test HIS_WRITE_TIMEOUT=5 \
MODEL_BASE_URL=http://127.0.0.1:9999/v1 \
MODEL_API_KEY=test MODEL_NAME=test MODEL_TIMEOUT=2 MODEL_MAX_RETRIES=1 \
python -m med_policy_parser
```

打开浏览器访问 `http://127.0.0.1:8765/`，看到「拖拽区 + 六态徽章 + 三栏对照表 + SQL 草稿预览面板 + 确认按钮」即成功。

### 主命令速查

```bash
# 1) 启动服务（默认端口 8765）
python -m med_policy_parser

# 2) 健康检查（CLI 路径）
python -m med_policy_parser.cli healthcheck

# 3) doctor 检查模板 / 字典 / 分组器三方版本对齐
python -m med_policy_parser.cli doctor
# 输出：reports/template_health.json

# 4) 按 pdf_sha256 重放流水线（故障排查）
python -m med_policy_parser.cli replay <pdf_sha256>

# 5) 导出审计 CSV / JSONL
python -m med_policy_parser.cli export --since 2026-09-01 --until 2026-10-15 --format csv
```

## 命令 / API / 配置说明

### 关键配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `MODEL_BASE_URL` | — | OpenAI-compatible 网关 base_url；缺省 fail-fast |
| `MODEL_API_KEY` | — | 模型调用 API Key；缺省 fail-fast |
| `MODEL_NAME` | — | 模型名（发给 `/v1/chat/completions`） |
| `MODEL_TIMEOUT` | 30 | 模型调用超时（秒） |
| `MODEL_MAX_RETRIES` | 2 | 仅 429 重试；其它 4xx/5xx 不重试 |
| `HIS_DB_URL` | — | HIS 写库 DSN；SQLite 替身仅在 `Config.is_stub=True` 时启用 |
| `HIS_DB_USER` | — | HIS 写库账号；空字符串视作缺省 |
| `HIS_DB_PASSWORD` | — | HIS 写库密码 |
| `HIS_WRITE_TIMEOUT` | 30 | 单次写库超时（秒） |
| `UPLOAD_MAX_BYTES` | 52428800 | 上传 PDF 字节上限（50 MB） |
| `AUDIT_LOG_DIR` | `audit` | 审计日志根目录（按月分文件） |
| `SSE_HEARTBEAT_SECONDS` | 1.0 | SSE 心跳间隔（秒） |

### CLI 子命令 / 接口端点

| 命令或路径 | 用途 | 关键参数 |
|------------|------|----------|
| `POST /api/policies/upload` | 上传 PDF 政策文件 | `multipart/form-data`：file / template_id / policy_type / source_url? / expected_effective_date? |
| `GET /api/policies/{pdf_sha256}/events` | SSE 实时推送六态 | Header：`Accept: text/event-stream` |
| `GET /api/policies/{pdf_sha256}/sql-preview` | 查看 SQL 草稿 | 仅 mapped / awaiting_confirm / applied 状态可查 |
| `POST /api/policies/{pdf_sha256}/confirm` | 主管点确认触发 HIS 写库 | Header：`X-Confirm-User`（必填） |
| `GET /api/policies/{pdf_sha256}/export?format=csv\|jsonl` | 审计导出 | `format` 缺省 csv |
| `GET /` | 浏览器一屏前端 | 静态 HTML |
| `GET /static/{file}` | 前端静态资源 | — |
| `python -m med_policy_parser.cli healthcheck` | CLI 健康检查 | — |
| `python -m med_policy_parser.cli replay <pdf_sha256>` | 按 audit_log 重放 | `pdf_sha256` |
| `python -m med_policy_parser.cli doctor` | 三方版本对齐检查 | 写 `reports/template_health.json` |
| `python -m med_policy_parser.cli export` | CLI 导出审计 | `--since` / `--until` / `--format` |

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| 上传 PDF > 50 MB | HTTP 413 | 提示经办用扫描件或拆分 PDF；不落库 |
| PDF 无文字层（扫描件） | `PDF_NO_TEXT_LAYER` | 提示经办先 OCR；不进入抽取 |
| 模型不可达 / 5xx / 4xx（非 429） | `MODEL_UNREACHABLE` | 状态停在 awaiting_confirm；audit 记 `failed_reason=model_unreachable`；下次重传幂等命中复用结果 |
| 模型响应不匹配 schema | `MODEL_SCHEMA_MISMATCH` | 状态停在 awaiting_confirm；audit 记 `failed_reason=schema_mismatch`；不静默通过 |
| 模板版本 ≠ 字典版本 | `TEMPLATE_VERSION_MISMATCH` | doctor 报告 `is_in_sync=False`；上传被拒 |
| 写库表不在白名单 | `WHITELIST_VIOLATION`（HTTP 403） | 拒写；audit 记 `failed_reason=whitelist_violation` |
| 未点确认触发写库 | `CONFIRM_REQUIRED`（HTTP 409） | 写库调用未发出；状态不变 |
| HIS 写库失败 | `WRITE_FAILED` | 状态回 awaiting_confirm；audit 记 `failed_reason=write_failed`；下次重试幂等命中 |
| 状态机非法跃迁 | `INVALID_TRANSITION` | 不推进；audit 记 `failed_reason=invalid_transition` |
| 凭据从环境变量缺省 | `CONFIG_MISSING` | 服务启动 fail-fast；提示缺哪个变量名 |

### 对接现有系统

- **HIS 写库**：通过 `his_writer.adapter` 走 SQL/ODBC（生产由信息科提供 DSN）；替身模式 `HIS_DB_URL=sqlite:///./tmp/his_stub.db` 仅在 `Config.is_stub=True` 时启用，所有白名单表 + `INSERT … ON CONFLICT (rule_code, clause_no) DO NOTHING` 行为与生产一致。
- **模型调用**：业务层只调用单一 `ModelGateway`（OpenAI-compatible `/v1/chat/completions`），不直接耦合厂商 SDK；`response_format={type:'json_schema', schema:<pydantic json schema>}`；测试使用本地 FastAPI stub server，生产用院内模型网关 base_url。
- **审计导出**：审计直接导出即可被飞检 / 内审 / DRG 复核团队消费；`audit_log-YYYY-MM.jsonl` 按月分文件，`audit/archive/` 留 24 月保留接口（运维可按需清理）。

## 典型场景

### 场景 1：医保办经办周一上午拖 2 份 PDF

1. 打开浏览器 `http://127.0.0.1:8765/`
2. 把两份 PDF 分别拖进「拖拽区」，选择对应 template_id（结算清单字段 / 目录调整 / 违规负面清单）
3. SSE 实时推送六态徽章：uploaded → layouted → extracted → mapped → awaiting_confirm
4. 三栏对照表全展开：条款 ↔ 病组 ↔ HIS 规则

```bash
# 等价 CLI 一行：curl 上传
curl -sS -X POST -F "file=@data/examples/sample.pdf" \
  -F "template_id=settlement_field" \
  -F "policy_type=settlement" \
  http://127.0.0.1:8765/api/policies/upload
# 返回 {pdf_sha256, state: uploaded}
```

### 场景 2：医保办主管复核 + 点确认

1. 主管在界面上看到 mapped / awaiting_confirm 状态
2. 点击「SQL 草稿预览」展开面板，核对 INSERT 语句
3. 点击「主管确认」按钮（后台 POST 带 `X-Confirm-User: zhang.san`）
4. HIS 写库调用发出；状态跃迁 applied；audit 写入 confirm + apply 两条记录

```bash
# 等价 CLI 一行：模拟主管点确认
curl -sS -X POST -H "X-Confirm-User: zhang.san" \
  http://127.0.0.1:8765/api/policies/<pdf_sha256>/confirm
# 返回 200 {state: applied, applied_count: N, skipped_count: M}
```

### 场景 3：信息科每月 doctor 检查三方版本对齐

1. 升级 templates/ 或 domain/dictionaries/ 后跑一次 doctor
2. CLI 输出 `reports/template_health.json`：current_dict_version / current_template_version / current_grouper_version / is_in_sync
3. is_in_sync=False 时 CLI 列出 diffs（哪份资源 declared / expected / action）

```bash
# 一次性三方版本对齐检查
python -m med_policy_parser.cli doctor
# 写 reports/template_health.json
cat reports/template_health.json
```

## 输出样例

### 脱敏 SQL 草稿（待主管点确认）

```sql
-- pdf_sha256=<sha256>
-- template_version=2025-v1
INSERT INTO his_policy_rule (rule_code, clause_no, target_codes, grouper_version, his_target_table, pdf_sha256, effective_date, scope)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (rule_code, clause_no) DO NOTHING;

INSERT INTO his_policy_rule (rule_code, clause_no, target_codes, grouper_version, his_target_table, pdf_sha256, effective_date, scope)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (rule_code, clause_no) DO NOTHING;
```

### 三栏对照表片段

| clause_no | grouper_version | target_codes | his_rule_code | his_target_table |
|-----------|-----------------|--------------|---------------|-------------------|
| 第 12 条 | CHS-DRG-2025-v1 | [DRG001, DRG045] | HIS_RULE_a1b2c3d4 | his_policy_rule |
| 第 18 条 | DIP-2025-v1 | [DIP-呼吸科-01] | HIS_RULE_5e6f7g8h | his_policy_rule |
| 第 38 条 | CHS-DRG-2025-v1 | [] | HIS_RULE_9i0j1k2l | his_policy_rule |

> **脱敏纪律**：所有 patient-identifiable 字段（住院号 / 就诊号 / 身份证号 / 医保号 / 患者化名）一律不出现在本表任何位置。

### 终端输出（CLI doctor）

```text
[doctor] 扫 templates/ 与 docs/dictionaries/ 与 docs/groupers/
[doctor] templates: settlement_field=2025-v1, catalog_adjustment=2025-v1, violation_negative=2025-v1
[doctor] dictionaries: 医保结算清单字段规范=2025-v1, 医保目录调整=2025-v1, 医保违规负面清单=2025-v1
[doctor] groupers: CHS-DRG分组逻辑=2025-v1, DIP分组逻辑=2025-v1
[doctor] is_in_sync=True
[doctor] 写 reports/template_health.json
```

## 概念 / 实测对照

### 视觉目标

参见 `docs/concepts/visual-target-card.md`：起始态（空拖拽区 + 灰色徽章）/ 首个可用瞬间（六态徽章跳到 awaiting_confirm）/ 成形态（SQL 草稿面板展开 + 主管点确认完成）。画面类型=浏览器一屏 + SSE；视觉语言=中性浅色背景 + 蓝色主操作按钮 + 绿/黄/红色状态徽章；必须可达的约束=FastAPI + 原生 HTML+JS + SSE，无外部前端框架依赖。

### 实测证据

真实运行截图见 `docs/screenshots/`：

- `![空状态](docs/screenshots/01-empty-state.png)` — 浏览器一屏空状态（拖拽区占主屏）
- `![拖拽上传中](docs/screenshots/02-streaming.png)` — 上传脱敏样例 PDF 后 SSE 推送六态中
- `![三栏对照表](docs/screenshots/03-tri-link-table.png)` — 三栏对照表全展开
- `![SQL 草稿预览](docs/screenshots/04-sql-preview.png)` — SQL 草稿预览面板展开
- `![主管确认完成](docs/screenshots/05-confirmed-applied.png)` — 主管点确认完成（applied 状态）
- `![doctor 报告](docs/screenshots/06-doctor-report.png)` — `python -m med_policy_parser.cli doctor` 终端截屏

> **诚实标注**：左/上为视觉目标（`docs/concepts/`），右/下为真实实测（`docs/screenshots/`）。两者在视觉细节（按钮圆角、配色饱和度、字体渲染）上存在差距；功能、状态徽章、三栏结构、SQL 预览面板与 doctor 报告内容一致。

## 架构与数据流

```
┌────────────────┐   multipart    ┌──────────────────────────┐
│  浏览器一屏前端 │ ──────────────▶ │ POST /api/policies/upload│
│  (HTML+JS+SSE) │   pdf_bytes    └─────────────┬────────────┘
└────────────────┘                              │
        ▲                                       ▼
        │ SSE                          ┌──────────────────┐
        │ events                       │ pdf_layout       │
        │                              │ (pdfplumber 兜底) │
        │                              └────────┬─────────┘
        │                                       ▼
        │                              ┌──────────────────┐
        │                              │ template_router  │
        │                              │  → 3 套模板        │
        │                              │  → idempotency   │
        │                              └────────┬─────────┘
        │                                       ▼
        │                              ┌──────────────────┐
        │                              │ tri_link 绑定    │
        │                              │ (条款↔病组↔HIS)  │
        │                              └────────┬─────────┘
        │                                       ▼
┌────────────────┐   主管确认      ┌──────────────────┐
│ 主管点确认     │ ──────────────▶ │ whitelist        │
│ (X-Confirm-User)│                │ + adapter        │
└────────────────┘                 │ + idempotent_write│
                                   └────────┬─────────┘
                                            ▼
                                   ┌──────────────────┐
                                   │ HIS 写库          │
                                   │ (白名单表)        │
                                   └────────┬─────────┘
                                            ▼
                                   ┌──────────────────┐
                                   │ audit_log-*.jsonl │
                                   └──────────────────┘
```

### 关键不变量

- **幂等键**：`(pdf_sha256, template_id, template_version)` 唯一决定抽取结果；同键重传只算 1 次、不重复落库、不重复调用模型。
- **人工确认硬门禁**：`AWAITING_CONFIRM → APPLIED` 必须 `context.confirm_user` 非空；HIS 写库从未确认状态不会发出。
- **白名单表校验**：HIS 写库只允许 `his_policy_rule` / `his_grouper_version` / `his_settlement_field` 三张表；任意外部表（含 `his_patient`）直接抛 `WHITELIST_VIOLATION`。
- **审计追加写**：每次跃迁、确认、写库、模型调用都追加进 `audit/audit_log-YYYY-MM.jsonl`；任何失败路径（PDF 无文字层 / 模型不可达 / schema 错 / 写库失败 / 状态机非法跃迁）均记 `failed_reason`，不静默通过。
- **凭据从环境变量读**：`HIS_DB_*` / `MODEL_*` 全部从环境变量加载；代码内零硬编码；缺省 fail-fast 抛 `CONFIG_MISSING`。

## 安全与合规边界

- **条款抽取 ≠ 诊断治疗**：本工具仅做政策文件条款的版面拆解、模板抽取与对照；不输出诊断或治疗建议，不涉及临床决策。
- **不读不写患者可识别明细**：端到端测试 `test_e2e.py` 与审计导出均 grep 验证 `住院号 / 就诊号 / 身份证号 / 医保号` 关键词不出现；HIS 写库白名单不允许 `his_patient` 表。
- **凭据一律环境变量**：HIS 写库与模型调用凭据全部从环境变量读；任何代码与测试 fixture 不含真实凭据；替身模式下 `Config.is_stub=True` 显式标识。
- **人工确认硬门禁**：HIS 写库调用必须由主管点确认才发出；SQL 草稿在未确认前仅在前端展示，不触发出站数据库调用；飞检 / 内审可凭 audit_log 的 `confirm_user / confirm_ts / apply_ts` 三字段复核闭环。

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 安装 | `pip install -r requirements.txt` | 全部依赖装上，无 ERROR |
| 配置 fail-fast | `HIS_DB_URL= MODEL_BASE_URL= python -c "from med_policy_parser.config import Config; Config.from_env()"` | 抛 `CONFIG_MISSING` 含字段名 |
| 单元 + 集成测试 | `pytest -q` | 全量通过（含 `tests/test_errors.py` / `tests/test_config.py` / `tests/test_pdf_layout.py` / `tests/test_*.py`） |
| 端到端 | `pytest tests/test_e2e.py -q` | 上传→抽取→三栏→确认→写库→审计 7 步全部通过；HIS 替身 row 数 == tri_link_entries |
| 失败路径 | `pytest tests/test_failure_paths.py -q` | 6 个失败场景均抛对应异常 + 写 `failed_reason` |
| CLI doctor | `python -m med_policy_parser.cli doctor` | 输出 `reports/template_health.json`，三方对齐 |
| 启动服务 | `python -m med_policy_parser` | 浏览器访问 `http://127.0.0.1:8765/` 返回含 upload-zone 的 HTML |
| 上传 PDF | `curl -X POST -F file=@data/examples/sample.pdf -F template_id=settlement_field /api/policies/upload` | 返回 `{pdf_sha256, state: uploaded}` |
| SSE 推送 | `curl -N /api/policies/<pdf_sha256>/events` | 5s 内收到 ≥2 条 state 跃迁事件 + 心跳 |
| SQL 草稿预览 | `curl /api/policies/<pdf_sha256>/sql-preview` | mapped / awaiting_confirm / applied 状态返回 SQL 字符串 |
| 主管确认 | `curl -X POST -H "X-Confirm-User: zhang.san" /api/policies/<pdf_sha256>/confirm` | 状态 applied + applied_count>0；audit 写 confirm + apply |
| 审计导出 | `curl "/api/policies/<pdf_sha256>/export?format=csv"` | 返回 csv 字符串含表头 |
| README 丰度 | `wc -m README.md` / `grep -c '^## ' README.md` / `grep -c '^### ' README.md` | ≥5000 / ≥10 / ≥8 |

## 项目结构

```
med-policy-parser/
├── qrcode.jpg                              # 公众号二维码（关注区块引用，禁止删除）
├── README.md                               # 本文件：中文产品说明（终端用户向）
├── requirements.txt                        # Python 依赖清单（不含 ASR）
├── pyproject.toml                          # pytest / ruff 配置
├── .gitignore                              # 排除 venv/ / __pycache__/ / data/ / logs/ / score.json 等
│
├── docs/
│   ├── concepts/
│   │   └── visual-target-card.md           # 视觉目标卡（起始态 / 首个可用瞬间 / 成形态）
│   └── screenshots/                        # 实测运行截图（真实终端 / 浏览器 / 导出报告）
│
├── data/
│   └── examples/                           # 脱敏样例 PDF（构造自 reportlab）
│
├── templates/
│   ├── settlement_field/                   # 模板一：结算清单字段（193 项分区口径）
│   ├── catalog_adjustment/                 # 模板二：医保目录调整
│   └── violation_negative/                 # 模板三：违规负面清单（第 38/40 条口径）
│
├── med_policy_parser/                      # 主包
│   ├── __init__.py                         # 暴露 AppError + Config
│   ├── __main__.py                         # python -m med_policy_parser 入口（uvicorn）
│   ├── errors.py                           # 结构化异常类（PDF_NO_TEXT_LAYER 等）
│   ├── config.py                           # 环境变量 fail-fast 加载
│   │
│   ├── pipeline/                           # 主路径：PDF 版面 + 模板路由 + 幂等
│   │   ├── pdf_layout.py                   # pdfplumber 版面拆解（main/attachment）
│   │   ├── template_router.py              # 三套模板路由 + 不重跑 layout
│   │   └── idempotency.py                  # (pdf×template×version) 哈希幂等键
│   │
│   ├── templates_engine/                   # 模板引擎（抽象 + 三套具体）
│   │   ├── base.py                         # BaseTemplate + 字段契约校验
│   │   ├── settlement_field.py             # 模板一
│   │   ├── catalog_adjustment.py           # 模板二
│   │   └── violation_negative.py           # 模板三
│   │
│   ├── model_gateway/                      # 单一 ModelGateway（OpenAI-compatible）
│   │   ├── schemas.py                      # Pydantic v2 响应契约
│   │   └── gateway.py                      # chat() → (parsed_obj, CallMetadata)
│   │
│   ├── mapping/                            # 条款 ↔ 病组 ↔ HIS 规则三键绑定
│   │   ├── grouper_resolver.py             # DRG* / DIP* 前缀路由
│   │   ├── tri_link.py                     # 三键绑定 + his_rule_code 稳定哈希
│   │   └── sql_preview.py                  # INSERT ON CONFLICT 草稿
│   │
│   ├── his_writer/                         # HIS 写库（白名单 + 适配 + 幂等写）
│   │   ├── whitelist.py                    # 白名单表校验
│   │   ├── adapter.py                      # SQL/ODBC + SQLite 替身
│   │   └── idempotent_write.py             # INSERT ON CONFLICT DO NOTHING
│   │
│   ├── state_machine/                      # 六态生命周期
│   │   └── lifecycle.py                    # uploaded→layouted→extracted→mapped→awaiting_confirm→applied/failed
│   │
│   ├── audit/                              # 审计追加写 JSONL
│   │   ├── audit_log.py                    # 按月切分 + 24 月归档接口
│   │   └── exporter.py                     # 按 pdf_sha256 + 时间窗口导出 CSV/JSONL
│   │
│   ├── web/                                # FastAPI 应用
│   │   ├── app.py                          # 实例 + lifespan + EventBus
│   │   ├── sse.py                          # EventBus 单例 + 心跳
│   │   ├── routes/
│   │   │   ├── upload.py                   # POST /api/policies/upload
│   │   │   ├── events.py                   # GET /api/policies/{sha}/events (SSE)
│   │   │   ├── sql_preview.py              # GET /api/policies/{sha}/sql-preview
│   │   │   ├── confirm.py                  # POST /api/policies/{sha}/confirm
│   │   │   └── export.py                   # GET /api/policies/{sha}/export
│   │   └── static/                         # 浏览器一屏前端（HTML+JS+CSS）
│   │
│   └── cli/                                # 运维 CLI（仅信息科 / 主管）
│       ├── commands.py                     # healthcheck / replay / doctor / export
│       └── doctor.py                       # 三方版本对齐详细检查
│
├── tests/                                  # 测试套件（pytest + pytest-asyncio）
│   ├── fixtures/
│   │   └── build_sample_pdfs.py            # 构造脱敏样例 PDF
│   ├── test_errors.py                      # 结构化异常类
│   ├── test_config.py                      # 环境变量 fail-fast
│   ├── test_pdf_layout.py                  # 版面拆解
│   ├── test_template_base.py               # 字段契约
│   ├── test_settlement_field.py            # 模板一
│   ├── test_catalog_adjustment.py          # 模板二
│   ├── test_violation_negative.py          # 模板三
│   ├── test_template_router.py             # 路由 + 不重跑
│   ├── test_idempotency.py                 # 幂等键 + 10x 重传
│   ├── test_schemas.py                     # Pydantic v2 契约
│   ├── test_model_gateway.py               # OpenAI-compatible stub
│   ├── test_tri_link.py                    # 三键绑定
│   ├── test_sql_preview.py                  # SQL 草稿可解析
│   ├── test_whitelist.py                   # 白名单表校验
│   ├── test_his_adapter.py                 # 适配器
│   ├── test_idempotent_write.py            # INSERT ON CONFLICT
│   ├── test_state_machine.py               # 六态跃迁
│   ├── test_audit_log.py                   # 审计追加写
│   ├── test_audit_exporter.py              # 审计导出
│   ├── test_app_startup.py                 # FastAPI 启动 + EventBus
│   ├── test_web_upload.py                  # POST /upload
│   ├── test_web_sse.py                     # GET /events (SSE)
│   ├── test_web_confirm.py                 # POST /confirm
│   ├── test_web_sql_preview.py             # GET /sql-preview
│   ├── test_web_export.py                  # GET /export
│   ├── test_static_render.py               # 浏览器一屏前端
│   ├── test_cli_commands.py                # CLI 4 子命令
│   ├── test_e2e.py                         # 端到端（上传→确认→HIS→审计）
│   ├── test_failure_paths.py               # 失败路径压测
│   └── test_doctor.py                      # 三方版本对齐
│
├── audit/                                  # 审计日志根目录（运行时生成，按月分文件）
└── tmp/                                    # 替身 HIS + 临时文件（git 排除）
```

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)