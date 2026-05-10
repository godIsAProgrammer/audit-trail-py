# 环境说明

- 项目语言:Python,运行在 Python 3.12
- Docker 基础镜像:`python:3.12`
- 容器工作目录:`/app`
- 构建时会把项目根目录的仓库文件复制到 `/app`
- 项目只使用 Python 标准库(`http.server` / `json` / `re` / `secrets` / `bisect` / `datetime` / `urllib` / `unittest`),不需要第三方依赖
- 默认启动命令:`python -m audit_trail.server`,监听 `0.0.0.0:8805`
- 默认验证命令:`python -m unittest discover -s tests`
- HTTP 端点:`GET /health`、`GET /events`、`POST /events`、`POST /events/bulk`、`GET /events/{id}`、`GET /actors/{actor_id}/timeline`、`GET /targets/{target}/history`、`GET /metrics`
- 默认 fixture:3 条事件(`u_alice user.create user:42`、`u_alice user.update user:42`、`u_bob role.assign user:42`)
- 校验:`actor_id` 匹配 `^u_[a-z0-9_]{2,40}$`,`action` 匹配 `^[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,31}$`,`target` 长度 `1..200`,`metadata` 序列化后 ≤ `4096` 字节,`ip` 为 IPv4 dotted-quad
- 二级索引:`_by_actor` / `_by_target`(map → event_id list)、`_action_counts` Counter、`_sorted_recorded` 按 recorded_at 排序
- Dockerfile 会把 `/app` 初始化为 `main` 分支 Git 仓库,并创建一个初始提交

## 手动验证命令

```bash
docker build -t audit-trail-py .
docker run --rm -d -p 8805:8805 --name audit-trail-qc audit-trail-py
curl http://127.0.0.1:8805/health
curl http://127.0.0.1:8805/events
curl 'http://127.0.0.1:8805/events?actor_id=u_alice'
curl 'http://127.0.0.1:8805/events?action=role.assign'
curl 'http://127.0.0.1:8805/events?since=2026-05-09T10:06:00Z'
curl http://127.0.0.1:8805/metrics
curl http://127.0.0.1:8805/actors/u_alice/timeline
curl 'http://127.0.0.1:8805/targets/user%3A42/history'
curl -X POST http://127.0.0.1:8805/events \
  -H 'content-type: application/json' \
  -d '{"actor_id":"u_carol","action":"post.publish","target":"post:99",
       "metadata":{"draft":false},"ip":"10.0.0.3","occurred_at":"2026-05-10T08:00:00Z"}'
curl -X POST http://127.0.0.1:8805/events/bulk \
  -H 'content-type: application/json' \
  -d '{"events":[{"actor_id":"u_alice","action":"user.delete","target":"user:50","occurred_at":"2026-05-10T09:00:00Z"},
                 {"actor_id":"BAD","action":"user.delete","target":"user:51","occurred_at":"2026-05-10T09:01:00Z"}]}'
curl 'http://127.0.0.1:8805/events?limit=0'
curl 'http://127.0.0.1:8805/events?since=yesterday'
curl http://127.0.0.1:8805/whatever
docker stop audit-trail-qc
docker run --rm audit-trail-py python -m unittest discover -s tests
docker run --rm audit-trail-py pwd
docker run --rm audit-trail-py git status --short
```
