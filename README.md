# audit-trail-py

极简「审计日志 + 合规追溯」服务,基于 Python 标准库 `http.server` / `json` / `re` /
`secrets` / `bisect` / `datetime` 实现,不依赖任何第三方包。
用于演示「事件录入 → 校验 → 二级索引 → 按 actor / target / time 查询 → metrics」的核心流程。

## 端点

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 返回 `{"ok":true}` |
| GET | `/events` | 列事件,支持 `?actor_id=` / `?action=` / `?target=` / `?since=` / `?until=` / `?limit=`(默认 50,上限 500),按 `occurred_at` desc 然后 `id` desc |
| POST | `/events` | 创建一条事件,响应 `{"event":{...}}`,201 |
| POST | `/events/bulk` | 批量创建,body `{"events":[{...}]}`,数组长度 1..200,逐项独立成败,顶层 200 |
| GET | `/events/{id}` | 取事件详情,404 `event_not_found` |
| GET | `/actors/{actor_id}/timeline` | 某 actor 操作时间线,空 actor 返 404 `actor_not_found` |
| GET | `/targets/{target}/history` | 某 target 被操作历史,target 需 url-encode |
| GET | `/metrics` | 索引概况:`total_events` / `distinct_actors` / `distinct_targets` / `distinct_actions` / `actions`(每个 action 的计数) / `last_recorded_at` |

## 数据模型

`POST /events` 请求体:

```json
{
  "actor_id": "u_alice",
  "action": "user.update",
  "target": "user:42",
  "metadata": {"changed": ["email"]},
  "ip": "10.0.0.1",
  "occurred_at": "2026-05-09T10:05:00Z",
  "id": "evt_20260509100500_a1b2c3"
}
```

| 字段 | 约束 |
| --- | --- |
| `actor_id` | 必填,匹配 `^u_[a-z0-9_]{2,40}$` |
| `action` | 必填,匹配 `^[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,31}$`(`namespace.verb`) |
| `target` | 必填,长度 `1..200` |
| `metadata` | 选填,object;序列化后 ≤ `4096` 字节 |
| `ip` | 选填,IPv4 dotted-quad 字符串(每段 0..255) |
| `occurred_at` | 必填,ISO 8601 字符串(带 `Z` 或时区偏移) |
| `id` | 选填,匹配 `^evt_\d{14}_[A-Za-z0-9]{6}$`,全局唯一,服务端不提供时自动生成 |

服务端额外回填:

| 字段 | 含义 |
| --- | --- |
| `recorded_at` | 服务端写入时间(ISO 8601,UTC) |

## 默认数据

启动后内存中已有 3 条事件:

| event_id | actor_id | action | target | occurred_at |
| --- | --- | --- | --- | --- |
| auto | `u_alice` | `user.create` | `user:42` | `2026-05-09T10:00:00Z` |
| auto | `u_alice` | `user.update` | `user:42` | `2026-05-09T10:05:00Z` |
| auto | `u_bob` | `role.assign` | `user:42` | `2026-05-09T10:10:00Z` |

## 校验

```python
ACTOR_ID_PATTERN = re.compile(r"^u_[a-z0-9_]{2,40}$")
ACTION_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,31}$")
EVENT_ID_PATTERN = re.compile(r"^evt_\d{14}_[A-Za-z0-9]{6}$")
IPV4_PATTERN = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")

MAX_TARGET_LEN = 200
MAX_METADATA_BYTES = 4096
MAX_BULK = 200
MAX_LIMIT = 500
DEFAULT_LIMIT = 50
```

任何字段不通过校验都抛 `ValidationError`,`router` 把异常映射为 4xx + JSON `{"error":"...","code":"..."}`。

## 索引结构

```python
_events: dict[str, Event]            # 主表
_by_actor: dict[str, list[str]]      # actor_id -> [event_id]
_by_target: dict[str, list[str]]     # target   -> [event_id]
_action_counts: Counter              # action   -> count
_sorted_recorded: list[tuple[datetime, str]]  # bisect.insort 维护按 recorded_at 升序
```

`list_events` 优先按 `actor_id` / `target` 走二级索引,再做剩余过滤。

## 本地运行

本机需要 Python 3.11 或更高版本。项目只用标准库,不需要 `pip install`。

```bash
python -m unittest discover -s tests
python -m audit_trail.server
```

默认监听 `0.0.0.0:8805`,可通过 `PORT` 覆盖:

```bash
PORT=18805 python -m audit_trail.server
```

## 请求示例

健康检查:

```bash
curl http://127.0.0.1:8805/health
```

写一条事件:

```bash
curl -X POST http://127.0.0.1:8805/events \
  -H 'content-type: application/json' \
  -d '{"actor_id":"u_carol","action":"post.publish","target":"post:99",
       "metadata":{"draft":false},"ip":"10.0.0.3","occurred_at":"2026-05-10T08:00:00Z"}'
```

按 actor 查时间线:

```bash
curl http://127.0.0.1:8805/actors/u_alice/timeline
```

按 target 查历史(注意 url-encode `:`):

```bash
curl 'http://127.0.0.1:8805/targets/user%3A42/history'
```

按时间窗口查列表:

```bash
curl 'http://127.0.0.1:8805/events?since=2026-05-09T10:06:00Z&limit=10'
```

监控:

```bash
curl http://127.0.0.1:8805/metrics
```

## 关键文件

- `audit_trail/store.py`:`AuditStore` 内存存储 + 二级索引,`Event` 数据类,`create_event` / `bulk_create` / `list_events` / `actor_timeline` / `target_history` / `metrics`,`_validate_actor_id` / `_validate_action` / `_validate_target` / `_validate_metadata` / `_validate_ip` / `_validate_occurred_at`,`_generate_event_id`,`AuditError` / `ValidationError` / `NotFoundError` / `ConflictError`,`create_default_store`。
- `audit_trail/router.py`:`AuditRouter.handle(handler)` 解析 path / method / query,把异常映射成 4xx + `code`;`_ACTOR_TIMELINE` / `_TARGET_HISTORY` / `_EVENT_BY_ID` 路由正则;`_parse_limit` / `_parse_dt_query` 等辅助函数。
- `audit_trail/server.py`:入口 `python -m audit_trail.server`,从 `PORT` 环境变量读端口(默认 `8805`),用 `ThreadingHTTPServer`。
- `tests/test_store.py`:领域测试 27 项,覆盖 event id 生成、校验、bulk 部分成败、按 actor / action / target / since / until 查询、actor_timeline / target_history、metrics。
- `tests/test_router.py`:HTTP 端到端测试 19 项,覆盖 `/health`、`/metrics`、`/events` CRUD、`/events/bulk`、`/actors/{id}/timeline`、`/targets/{name}/history`、unknown route、method not allowed、invalid JSON。

## Docker 环境

确保 Docker Desktop 已启动。

```bash
docker build -t audit-trail-py .
docker run --rm -p 8805:8805 audit-trail-py
```

服务启动后:

```bash
curl http://127.0.0.1:8805/health
# 预期 {"ok":true}
```

容器内验证:

```bash
docker run --rm audit-trail-py python -m unittest discover -s tests
docker run --rm audit-trail-py pwd       # /app
docker run --rm audit-trail-py git status --short  # 干净
```

## 常见问题

### 为什么 `actor_id` 强制 `u_` 前缀?

是为了把审计事件里的 `actor_id` 与系统其他实体(`order_*`、`post:*`、`user:*` 这种 target id)
做明显区分。任何审计实体只要不是「能自称负责的主体」(用户、机器人、CI 任务),就不该
进 actor 字段。如果未来要支持机器人或服务账号,扩成 `^[us]_[a-z0-9_]{2,40}$`(`u_` = user、`s_` = service)就行,
不需要丢弃现有数据。

### 为什么 `_sorted_recorded` 用 `bisect.insort`?

写入是 append-only,但查询里有按 recorded_at 排序的需求(目前只有 `metrics.last_recorded_at`,但
未来要做 retention / TTL / 增量推送,顺序结构是必备)。`insort` 维护 `(recorded_at, id)` 升序
列表,O(logN) 查找位置 + O(N) 插入;在 N < 1e5 量级写入压力下没问题。换 `SortedList` 之类更好,
但要引第三方依赖。

### 为什么 `bulk_create` 要做"部分成败"?

数据迁移、历史导入、批量补录等场景里,客户端发的一批事件常常带脏数据;失败一项就拒整批
会让客户端要么按指数回退一条条试,要么自己实现一遍校验。当前实现里每项独立 try/except,
顶层 200,响应 `{"results":[{"event":{...}} 或 {"error":"...","code":"..."}]}`,客户端只要看哪条
是 `error` 就知道哪条要修。
