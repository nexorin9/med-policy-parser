# 视觉目标卡 — 医保办政策文件条款抽取与对照系统

## 画面类型

**浏览器一屏 + SSE 实时推送**（FastAPI + 原生 HTML/JS/CSS，无前端框架依赖）。

## 三个状态

### 起始态（页面刚打开）

- 顶部条：左侧 logo「医保办政策抽取」+ 右侧「健康检查」小灰按钮
- 主体上半屏：大块拖拽区（虚线边框），中央提示「把 PDF 政策文件拖到这里 → 自动识别结算清单 / 目录调整 / 违规负面清单」
- 拖拽区下方一排「template_id」三选一卡片（结算清单字段 / 医保目录调整 / 违规负面清单），默认未选
- 主体下半屏：三栏对照表占位（空表格，「等待上传 PDF」）
- 右下角：折叠的「SQL 草稿预览」面板
- 底部状态条：六态徽章全部灰色（uploaded / layouted / extracted / mapped / awaiting_confirm / applied）

### 首个可用瞬间（PDF 上传后 SSE 开始推送）

- 拖拽区上方：进度条开始走，附 PDF 文件名 + 文件大小 + pdf_sha256 前 8 位
- 三栏对照表：从空表格逐步填充，第一条 clause 出现时整行淡入
- 六态徽章依次点亮：uploaded → layouted → extracted → mapped → awaiting_confirm（前 5 个跳成绿色，最后一个保持黄色「待主管点确认」）
- 右上角弹出 toast：「版面拆解完成 / 模板抽取完成 / 三键绑定完成」

### 成形态（主管点确认完成）

- 六态徽章全部变绿；applied 徽章附「✓」勾
- 三栏对照表全展开，每行可点开看 clause_text 详情
- 「SQL 草稿预览」面板自动展开，显示多行 INSERT … ON CONFLICT
- 「主管确认」按钮变成「已确认 ✓」灰色禁用，旁边出现「audit 已写入 confirm_user=zhang.san confirm_ts=2026-10-15T07:30:00」
- 右上角弹出「HIS 写库完成」toast，含 `applied_count / skipped_count`

## 视觉语言

- **背景**：中性浅色 `#F8FAFC`
- **主操作按钮**：蓝色 `#2563EB`（拖拽确认 / 主管确认）
- **状态徽章**：
  - 灰色 `#94A3B8`（未到达）
  - 蓝色 `#2563EB`（进行中）
  - 绿色 `#10B981`（完成）
  - 黄色 `#F59E0B`（待人工）
  - 红色 `#EF4444`（失败）
- **字体族**：`system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei"`
- **信息层级**：六态徽章横排最显眼（顶部状态条）；三栏对照表占主屏；拖拽区次之；SQL 预览折叠；底部日志最不显眼
- **留白密度**：三栏对照表行高 32px，列与列之间 16px 间距；主屏密度中等

## 必须可达的约束（已确认依赖能做出来）

- ✅ FastAPI + Uvicorn（已在 `requirements.txt`）
- ✅ 原生 HTML + JavaScript + CSS（无构建步骤）
- ✅ Server-Sent Events（`text/event-stream`，心跳 1s）
- ✅ multipart/form-data 上传（`python-multipart`）
- ✅ Pydantic v2 BaseModel + JSON Schema
- ✅ httpx AsyncClient（异步模型调用）
- ❌ 不可出现：WebGL / 3D 场景 / 大型前端框架（Vue/React/Svelte）/ 视频背景

## 不可出现的元素

- 不画概念图里的「AI 大脑」拟人图标
- 不画「检察官 / 法官 / 陪审团」等西式法庭隐喻元素
- 不画「震撼」「高级感」等抽象形容词描述的图形
- 不画「一键演示（推荐）」按钮
- 不出现源上游开源项目名 / repo slug /「基于 XXX 项目」字样

## 字体与多语种

- 中文优先：`"PingFang SC", "Microsoft YaHei"`
- 等宽字体用于 SQL 草稿预览：`"JetBrains Mono", "Consolas", monospace`
- 不使用 emoji 作为信息标识（用文字标签 + 颜色徽章代替）