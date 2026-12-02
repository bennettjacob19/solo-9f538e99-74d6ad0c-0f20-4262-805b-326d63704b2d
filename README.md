# 时序准入控制台

Prometheus 高基数标签的运维治理小工具。删掉高基数标签后，新旧时序仍共用同一份
配额，所以不能只看单轮：准入时必须把**本轮候选**与**前两轮已发布**的样本合并，
按"指标名 + 剩余标签"去重后核算上限。本服务把抓取、试切、准入与发布放在一起，
并在抓取等待或失败时继续供出最近一次已发布的样本。

## 快速启动

```bash
docker compose up --build
```

- 控制台：<http://localhost:8080>
- 对外 Prometheus 抓取地址：<http://localhost:8080/metrics>
- 本地样例源：<http://localhost:9101/metrics>（可换数据 / 延迟 / 失败）

时序上限与历史保留轮数在启动时可设置：

```bash
SERIES_LIMIT=12 OPS_PORT=8090 HISTORY_LIMIT=50 docker compose up --build
```

## 概念与规则

- **时序身份** = 指标名 + 剩余标签（删标后的标签集合）。标签值为 `""` 的标签仍算标签。
- **删标清单**（试切用）每行一条，`#` 开头为注释：

  | 写法 | 含义 |
  | --- | --- |
  | `instance` | 所有指标删除 `instance` |
  | `instance, tenant` | 所有指标删除两个标签 |
  | `*: user_id` | 显式的全局写法 |
  | `http_requests_total: user_id` | 只对指定指标删标 |
  | `http_*: session_id` | 指标名支持 glob |
  | `http_requests_total user_id` | 空格分隔的等价写法 |

- **配额核算**：`合并去重 = 本轮不同时序 ∪ 前两轮已发布时序`；`合并去重 > 上限` 即超额。
  一轮被拒绝时不发布、不占用序号，也不改动已生效规则。
- **切规则的交接期**：删标后的首轮候选会与"删标前"的两轮同时计数，因此交接当轮的
  去重数可能偏高；等窗口被两轮删标后的样本占满，配额才回落到较小的时序数。上限需要
  为交接期留出余量，否则试切会被超额拒绝（拒绝时不影响已发布内容）。
- **旧样本沿用发布时的标签**：历史轮次保存其被准入时的标签集合；之后新的删标规则
  不会回溯影响它们参与核算。只有"本轮候选"会按候选清单删标。
- **同轮冲突**：两条样本删标后得到相同的 指标名+标签，即视为撞成同一时序，整轮拒绝，
  并显示冲突的剩余标签与两条原始标签。
- **原子生效**：试切准入通过时，删标规则与对外 `/metrics` 样本在同一临界区内一起切换。
  试切被拒绝时两者都保持原状。
- **并发**：抓取在后台线程执行，可同时提交多个；发布在锁内按提交顺序取序号。
  先抓完但后提交的轮次序号更靠后，配额核算也按发布顺序进行。
- **供数兜底**：抓取排队/进行中/失败时，对外 `/metrics` 继续返回最近一次已发布样本，
  响应头带 `X-Published-Seq` / `X-Published-At`。
- **换源追溯**：每个已发布轮次同时保存抓取时的**原始样本**（删标前完整标签）。换源查询
  选两个已发布轮次与较早轮次的一个对外时序，按"指标名 + 删标前完整标签"识别来源，逐轮
  追溯两轮各自的原始标签与值，并区分三种结局：来源未换（`same`）、来源仍在但改用别的
  对外标签（`relabelled`，列出新标签）、后一轮缺样即来源消失（`missing`；若同名同标签
  时序仍由别的原始样本供数，也在此分支列出接手来源）。查询在锁内只取两轮的冻结快照，
  比对在锁外进行，期间发布照常；快照到手后即使某轮被历史保留范围移出，仍返回完整结果，
  而对已移出轮次发起的新查询会提示该轮已过期。历史保留轮数由 `HISTORY_LIMIT` 控制
  （默认 100，最小 3）。

## 常用接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/metrics` | 对外样本（始终是最近已发布的一份） |
| GET | `/api/state` | 控制台状态（规则、配额、最近轮次、任务） |
| GET | `/api/rounds` | 已发布轮次列表 |
| GET | `/api/rounds/<seq>` | 单轮完整内容（含全部对外时序）；轮次过期返回 404 + `round_expired` |
| POST | `/api/source-trace` | 换源查询，见下 |
| POST | `/api/scrapes` | `{mode: "normal"\|"trial", drop_rules, retries}`，返回 202 + job |
| GET | `/api/scrapes/<id>` | 单任务状态与准入明细 |
| POST | `/api/drop-rules/validate` | 仅校验删标清单 |
| POST | `/api/sample` | 改样例源：`dataset` / `delay_ms` / `mode` |
| GET | `/api/sample/status` | 读取样例源当前数据集与行为 |
| POST | `/api/sample/reset` | 样例源恢复默认数据集与正常响应 |

### 换源查询 `POST /api/source-trace`

请求体：

```json
{"earlier_seq": 1, "later_seq": 3, "metric": "http_requests_total",
 "labels": {"job": "api", "user_id": "u2002"}}
```

- `earlier_seq` 必须严格小于 `later_seq`，且两轮都仍在历史保留范围内；任一缺失返回
  404，`code` 为 `round_expired`（曾发布但已移出）或 `round_not_found`（从未发布）。
- `metric` + `labels` 必须是较早轮次里真实存在的对外时序，否则 404 +
  `series_not_in_round`。
- 响应 `trace.later_status`：`same` / `relabelled` / `missing`；`source_changed` 与
  `later_missing` 为对应布尔位，`later.new_external` 仅在换标签时给出新对外样本，
  `earlier.sources` / `later.sources` 是两轮的原始样本（删标前完整标签与值）。

## 测试

```bash
python -m pytest -q
```

覆盖：解析、删标、冲突、跨轮配额、失败供数、并发发布顺序、试切原子生效、换源追溯
（未换 / 换标签 / 来源消失 / 被别的来源接手 / 轮次过期）、API 集成。

## 目录

```
app/
  core.py          准入核算、发布临界区、抓取任务、样例源代理、换源追溯
  metrics_parse.py Prometheus 文本格式的最小解析/渲染
  ops_web.py       控制台 Flask 应用（页面 + JSON API + 对外 /metrics）
  sample_source.py 本地样例源（可换数据、延迟、失败）
  templates/ static/  控制台前端（含值班页换源查询卡片）
tests/             pytest 用例
Dockerfile docker-compose.yml
```
