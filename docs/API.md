# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 首访人数与匿名副本

`read-feedback-summary` 与 `read-first-visits` 返回按读者去重后的首访人数：
`readers`、`located`、`not_located`、`pending`。每张牌仍各自记一条回执并参与停投
判断；`totals` 保持逐张回执的口径，`first_visits` 使用每位读者最早发出的那张牌
（同一秒按发出先后）。`read-first-visits` 不给 `epoch` 时取当前发布代际。

`submit-research-copy` 圈定一批读者并交件：

```json
{"submission": "batch-042", "scope": "willow-square", "epoch": 1, "at": 9000,
 "readers": ["reader-a", "reader-b", "reader-c"]}
```

`readers` 省略时圈定该站该代际截止时刻前有首张牌的全部读者，最多 12 人。读者被
分入三人组，每组恰好一个组号；若某读者已出现在之前交出的副本里，则整组一起带出，
保证多份副本并排时同组同进同出。任一被圈定读者（含带出的同伴）的首张牌没有回报
时，补报期内返回 409 `first_visit_pending`，过了补报期返回 409
`first_visit_missing`；分不出合规分组时返回 409 `unpartitionable_batch`。

响应中的 `copy` 就是交给研究室的匿名副本，只含 `submission` 和每组
`group`、`zones`、`hours`、`located`、`not_located`。区和钟点取自首张牌，钟点从
当天零点起按 3600 秒取整。`assignments` 是馆员可见的读者到组号映射。分组以
「区同组人数」优先、「钟点同组人数」其次取字典序最大，因此在不让另一侧减少的
前提下尽可能多看清一边；`clarity` 给出两侧各自看清的人数。

`read-research-copy` 用 `{"submission": "batch-042"}` 回读当时的分组，即使服务已在
原地用旧备份恢复。交件号重试不新增副本；同一交件号换内容返回 409
`submission_conflict`。

`snapshot` 命令加 `--research-copy <交件号>` 时，在备份清单的 `research_copy` 字段
同时给出该副本。
