# Codex 审阅：延迟与代码健康计划（2026-12-05）

> 获取方式：`codex exec`（0.172.0）只读，`CODEX_HOME` 指向临时目录，以绕开本机
> `~/.codex/config.toml` 里 `model_providers.magpie` 的鉴权校验冲突（未改动用户配置）。
> 输入：`docs/design/2026-12-05-latency-and-code-health-program.md` §6 的三个问题。
> 输出如下（原文）；处置见设计文档 §7.2。

1. **Stage A：边界尚未覆盖全。** 当前代码已有选择性注册（[cli.py](/C:/Users/echerlos/los-memory/memory_tool/cli.py:652)），与方案“遇到任意 `--help` 就全量注册”不完全一致。全量错误输出也未纳入 parity；错误用法可能显示不同的顶层 choices。全局选项值、`--`、缺值、未知选项、legacy 重写、禁用的 `approval` 和扩展加载失败也需要覆盖。

   最小修正：只对**能无歧义识别的核心命令**走快速路径，其余全量注册；复用 legacy 重写的选项识别逻辑，避免维护两套扫描器。以原全量 parser 为对照，比较 stdout、stderr、退出码，并加入上述边界。未知或含糊输入默认全量。

2. **Stage B：会有锁和旧快照风险。** 单线程只串行化 daemon 内的请求，挡不住其他进程写库；未结束的读事务或游标会保留旧快照并妨碍 checkpoint。现有 ledger 连接的 busy timeout 为 30 秒，超过方案的 5 秒请求超时（[schema.py](/C:/Users/echerlos/los-memory/memory_tool/ledger/schema.py:193)）。([sqlite.org](https://www.sqlite.org/wal.html?utm_source=openai))

   最小修正：先限定支持经验证的读命令；每请求结束关闭游标、结束事务，出错时丢弃连接；按实际数据库路径隔离连接，并让锁等待服从请求期限。用两个独立进程验证外部写入可见性、持锁超时和 WAL checkpoint。**写请求超时后不能自动重放**：提交可能已经成功，应返回结果未知，除非另有幂等机制。

   `SO_PEERCRED` 是 Linux 接口；其他平台须明确实现对应凭据校验或禁用 daemon。启动时在私有目录持有单实例锁，检查现有 socket 的类型、属主和活跃性；仅确认陈旧且锁内才能删除，避免误删活实例。验证双启动竞争及异常退出。([man7.org](https://www.man7.org/linux/man-pages/man7/unix.7.html?utm_source=openai))

3. **Stage C：现有证据不足以判定 approval 可删。** `dual_write_observe` 记录的是记忆写路径 cutover，不能证明 approval 迁移完成；approval 自身有 `local-only`、`dual-write`、`remote-only` 配置（[config.py](/C:/Users/echerlos/los-memory/memory_tool/migrate_out/approval/config.py:131)），且仓库仍有公开用法和迁移测试。

   最小修正：先建立明确范围的消费者清单；对每个部署记录远端接管证据、数据及未完成请求对账、调用方迁移、回退恢复演练和迁移回归结果，并规定观察窗口与通过阈值。缺任一证据即不通过。**没有消费者清单时，安全删除集为空**；静态不可达和覆盖率只能提供候选，不能证明外部消费者不存在。

本次只读检查了文档和相关代码，未修改文件，也未运行测试或长命令。