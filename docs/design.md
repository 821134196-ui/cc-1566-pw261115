# 设计说明：不复用、不混淆、可回放

## 1. 不变式

服务维持四条不变式，全部由 `Allocator.apply` 单点维护，测试 `test_fuzz.py` 在随机事件流上逐步校验：

1. **编号不重叠**：任意两个租约的区间不相交；一个编号只属于一个租约。
2. **单调签发**：`cursor` 只增不减；新租约的 `lo > 旧 cursor`。跨步预领对齐跳过的那段记入 `skipped`，从未属于任何租约。
3. **已用只增**：一个编号一旦确认就永远在某个租约的 `confirmed` 集合里，不会因为返还、过期、废弃而回到可用池。
4. **计数自洽**：`issued == confirmed + gaps`，`cursor == issued + skipped`。

第 3 条是关键：空档（已签发未确认）与已用（已确认）在持久状态里都由各自集合表达，服务从不构造「空闲池」，因此不存在「把空档当成可用编号再签发一次」的路径。返还/过期只是把租约标记为 closed，未确认编号**原地**成为永久空档。

## 2. 为什么恢复不会复用

恢复 = `for record in journal.replay(): allocator.apply(record)`。

- `apply` 是 (状态, 事件) 的纯函数，回放同一日志总得到同一状态（`test_replay_is_deterministic`、`test_scenario_ledgers_are_replay_stable`）。
- 恢复不信任任何未落盘的申请者记忆；它只读日志里的租约与 `cursor`。由于 `cursor` 单调且新租约 `lo` 由 `cursor` 推导，重启后签发的编号必然大于日志中所有已签发编号。
- 已返还/已过期/已废弃的编号仍在某条租约里且 `gaps()` 会报告它们；新租约的 `lo` 不经过它们。

因此「恢复时复用已离开服务的编号」在状态机层面不可达，不依赖任何运行时检查。`test_numbers_are_never_reused_after_return` 与 20×500 的事件模糊测试兜底。

## 3. 崩溃窗口：记录已到盘 vs 未到盘

提交顺序：`apply`（内存）→ `journal.append`（写 + 可选 fsync）→ 回复。崩溃点只有两类：

| 崩溃点 | 日志 | 重启后 | 申请者同一 `corr` 重提 |
|---|---|---|---|
| append 之前 / 之中 | 无完整记录 | 状态不变 | 拿到新的首段区间（安全，因为确实没提交） |
| append 之后、回复之前 | 有记录 | 状态包含该区间 | 拿到**回执**（`repeated: true`），不产生第二个区间 |

回执（receipt）与状态变化写在**同一条日志记录**里，所以二者不会分裂。申请者通过 `receipt(corr)` / `last_epoch(tenant)` 判断自己的失败请求是否已提交，不依赖丢失的回复。`test_recovery_does_not_reissue_numbers_from_a_lost_ack` 与 `test_lost_before_commit_is_simply_not_there` 分别覆盖两侧。

若 `journal.append` 抛出（磁盘满、I/O 错），内存比磁盘多了一次转移。服务立即 poisoned，拒绝后续提交；重启回放只看到磁盘上的前缀，那个未落盘的转移被干净丢弃（`test_journal_failure_poisons_instead_of_lying`）。服务从不回复一个未持久化的编号。

## 4. 代理重复提交

代理会重发，甚至多个代理并发重发同一请求。判重键是 `corr`：

- `Allocator.apply` 在**任何状态变更之前**检查 `corr` 是否已在 `receipts` 中；重复直接抛 `duplicate`，状态逐字节不变（`test_duplicate_receipt_is_refused_on_reapply`）。
- `DurableService.submit` 在进入状态机之前先查回执，存在则原样返回并标 `repeated: true`，**不再写日志**（`test_proxy_retries_the_same_submission_many_times`、`test_two_different_attempts_from_the_same_caller_are_distinct`）。
- 因此重复提交的价格是 O(1) 查表，而不是额外的落盘。

## 5. 审计租户的严格递增

审计租户的规则是两条：

1. 预领一次一个号（`count != 1` 拒绝 `bad-range`）；
2. 确认值必须严格大于该租户的 `audit_high` 围栏。

围栏检查放在**租约查找和「已用」检查之前**，原因是：对审计租户来说，任何倒退的确认，其语义错误都是「序号流不再递增」，而不是「这个号恰好已经用过」。这样拒绝码稳定、可诊断（`audit-order`）。围栏随日志落盘，重启后仍然生效（`test_audit_fence_survives_recovery`）。

审计租户可以同时持有多个已签发未确认的号；严格递增约束的是**确认序列**，不是预领节奏。跨越未确认号去确认后面的号是允许的，被跨过的号以 `skipped-at-confirm` 出现在 `gaps()` 里——这正是审计场景里「空档 ≠ 已用」的典型形态。

## 6. 批量预领 vs 逐件确认

两策略在 `bench.py` 中对同一普通租户负载量化：

- **批量预领**：`n` 个号用 2 条日志记录（预领 + 一次确认），吞吐由单次日志写决定，与 `n` 基本无关。代价是：若在确认完成前崩溃并放弃该租约，未确认的整段尾巴成为空档，损失范围 `[0, n]`，随确认进度线性收缩。
- **逐件确认**：每号 2 条记录，吞吐随 `n` 线性下降。代价上限是**一个在途号**，与进度无关。

服务把这组数交给运维选型，而不是内置策略：`bench --n` 输出记录数、每秒吞吐、以及每个崩溃点的 `lost / lost_span / lost_ratio` 与来源。`test_batch_loss_shrinks_as_confirmation_progresses`、`test_item_loss_is_constant_regardless_of_progress` 固化了这两个形状。

## 7. 到期、归还与晚到

- `expire(now)` 只关闭 `deadline <= now` 且仍开着的租约；幂等（重复到期返回空列表）。逻辑时间由调用者给出，回放确定性。
- 到期租约的未确认号是永久空档（`expired-unclaimed`），**不回池**。
- 到期后的归还请求：被**幂等接受**并记录 `late: true` 与 `source: late-return-after-expiry`，但空档保持。这样：晚到的归还不会 4xx 折磨调用者，也不会悄悄抹掉损失，`gaps()` 会如实标出来源（`test_late_return_after_expiry_is_recorded_not_hidden`）。
- 提前归还（未到期）：租约关闭，剩余号成为 `returned-early` 空档，同样不回收（`test_numbers_are_never_reused_after_return`）。

## 8. 半行与坏尾

日志行格式 `<seq>|<crc32>|<json>`。`replay` 在第一条半行、CRC 不符或序号跳号处停止，返回有效前缀与被忽略字节数。恢复**从不**应用坏尾，因此「半条记录」不可能被当成已提交。运维可先看 `torn_bytes`，再 `repair_journal()` 截断（`test_torn_tail_is_ignored_not_applied`）。修复会重建内存状态，保证内存与截断后的磁盘一致。

## 9. 空档来源的推导

`gap_origin(lease, number, state)` 只读持久状态，因此回放稳定、可复现。优先级与语义：

| 顺序 | source | 触发条件 |
|---|---|---|
| 1 | `lost-attempt-abandoned` | 租约被 `abandon` 显式标记为丢失申请 |
| 2 | `late-return-after-expiry` | 租约到期且收到过期归还 |
| 3 | `expired-unclaimed` | 租约到期、未归还 |
| 4 | `returned-early` | 租约提前归还关闭 |
| 5 | `skipped-at-confirm` | 审计租户围栏或本租约更高确认跨过该号 |
| 6 | `reservation-jump` | 跨步预领对齐跳过的号 |
| 7 | `unconfirmed-open` | 租约仍开、只是还没确认 |

一个号可以有多个成因（如「跨步跳过 + 后来到期」），`causes` 给完整列表，`source` 给主因。`test_scenario_runs_and_explains_every_gap` 校验每个报告的空档都有合法来源，且 `source ⊆ causes`。

## 10. 可扩展性

- **单写者限制**：内存状态机 + 单日志天然串行。多写者需要日志级并发控制（如按租户分片各写一条日志），或把 `apply` 做成带 CAS 的持久记录层。状态机本身已把「事件 → 状态转移」做成纯函数，分层替换成本低。
- **日志大小**：当前保留完整历史以支持审计；生产可加检查点（`snapshot()` 已是完整序列化形态），截断已确认前缀。
- **编号上限**：`cursor` 为 Python 整数，无上限；实际部署按 64 位规划即可。
