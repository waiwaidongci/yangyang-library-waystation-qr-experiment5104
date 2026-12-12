# 运维说明

CLI 及 HTTP 使用同一 SQLite 文件。SEARCH_DB 可配置路径，SEARCH_HOST
和 SEARCH_PORT 可配置 HTTP 监听。默认绑定 127.0.0.1:8080。服务面向可信操作人员，
对外部署时由调用方提供认证、网络访问控制和 TLS。

连接开启外键校验，WAL 允许读取已提交快照。动作、审计及可选回执在同一写事务内
提交。业务拒绝会完整回滚当前动作。只读审计可以和业务动作并行。

维护时用 SQLite 的备份接口创建一致备份。恢复前停止进程并确认目标路径；
重启后运行 `python3 -m service.probe` 检查状态。容器重建时保留 Compose 卷。

## 匿名副本的保存

已交出的研究副本另记在数据库旁的 `<数据库路径>.research.jsonl` 追加日志中，并在
数据库内留有 `research_submission` / `research_group` / `research_member` 表。因此
运维快照恢复逐张回执后，研究室凭原交件号仍能回读到当时的分组；恢复不会让已交
副本失效。迁移或重建数据库目录时，请连同该 `.research.jsonl` 文件一起保留。

交件是写事务：同一交件号并发或重试只落一份，两份并发交件共享已定组的读者时，
两人总是落在同一组。备份命令加 `--research-copy <交件号>` 可在备份清单里一并
交付副本：

```sh
python3 -m service --db state/live.sqlite3 snapshot state/backup.sqlite3 --research-copy batch-042
```
