# 序号分配服务（可落盘）

一个单写进程、追加日志落盘的序号分配服务。核心目标有三条，每条都有对应测试：

| 目标 | 保证方式 | 测试 |
|---|---|---|
| 恢复时**不复用**任何已离开服务的编号 | 编号空间单调前进，`known` 只增不减；返还/过期/废弃的编号永久成为空档 | `test_invariants.py::test_numbers_are_never_reused_after_return`、`test_expired_numbers_are_a_permanent_gap_not_free_stock` |
| **预领空档 ≠ 已使用** | `metrics()` 分开报告 issued / confirmed / gaps；`gaps()` 给每个空档标来源 | `test_fuzz.py`、`test_scenarios.py::test_scenario_runs_and_explains_every_gap` |
| 审计租户的确认**严格递增** | 每个租户一条单调围栏 `audit_high`，确认先过硬围栏再入账 | `test_audit_confirmations_strictly_increase`、`test_audit_fence_survives_recovery` |

## 快速开始

```bash
# 依赖只有 Python 标准库；测试需要 pytest
python -m numbering replay              # 回放崩溃 / 重复提交 / 晚到归还
python -m numbering bench --n 3000      # 批量预领 vs 逐件确认的吞吐与损失
python -m numbering report --n 3000     # Markdown 报告（含每个空档来源）
python -m numbering demo                # 单个申请者崩溃账本

python -m pytest numbering/tests -q     # 68 个测试

python examples/quickstart.py           # 最短端到端示例
```

设置 `PYTHONPATH=.`，或在本仓库根目录直接运行。

## 模型

- **签发（issue）**：预领区间写入日志即算签发。
- **确认（confirm）**：申请者提交确认，编号才算使用。
- **空档（gap）**：已签发但未确认的编号。它永远留在原租约里，**不会再被签发给任何人**。
- 编号空间只向前走：`cursor` 单调不减，跨越的编号记为 `skipped`（从未属于任何人，既不是已用也不是空档）。
- 普通租户可以一次预领整段区间；审计租户一次只预领一个号，确认值必须严格递增。

## 落盘与崩溃语义

提交顺序固定为：改内存 → 追加日志记录 → `fsync` → 回复。日志是唯一裁决者：

- 记录**没到盘**：重启后回放看不到任何变化，重新提交安全。
- 记录**已到盘**：回放能看到状态变化和同一记录里的回执（receipt）。申请者用同一 `corr` 重提只会拿到回执，不会拿到第二段编号。
- 半行 / CRC 错误的尾部**不会**被应用；`DurableService.torn_bytes` 报告损坏字节数，`repair_journal()` 在人工确认后截断。
- 日志追加失败 → 服务进入 poisoned 状态并拒绝所有新提交，重启回放，绝不回复一个未落盘的编号。

## 批量预领 vs 逐件确认

`python -m numbering bench` 的实测（单进程、关闭 fsync、`n=3000`）：

| 策略 | 日志记录数 | 记录/编号 | 编号/秒 |
|---|---|---|---|
| 批量预领（一次预领 + 一次确认） | 2 | 0.001 | ~6,000,000 |
| 逐件确认（每号一对预领+确认） | 6000 | 2.000 | ~10,000 |

崩溃损失范围（预领后一直未确认的部分全部成为空档）：

| 策略 | 已确认进度 0% | 50% | 99% |
|---|---|---|---|
| 批量预领 | 100% (3000) | 50% (1500) | 1% (30) |
| 逐件确认 | 1 个 | 1 个 | 1 个 |

结论：批量预领把落盘成本压到常数，但损失范围是整个未确认尾段；逐件确认落盘成本线性，损失范围恒定为一个在途编号。服务不替你选，`bench` 把两者都量化，`gaps()` 把损失逐号列出。

## 空档来源（`gap_source`）

`gaps()` 返回的每个空档都带 `source`（主因）和 `causes`（完整成因列表）：

| source | 含义 |
|---|---|
| `unconfirmed-open` | 租约仍开着，编号已签发但尚未确认（可能只是「还没轮到」） |
| `skipped-at-confirm` | 审计租户的确认跨过了它（严格递增规则的副作用） |
| `returned-early` | 租约被提前归还，剩余编号成为永久空档 |
| `expired-unclaimed` | 租约到期，未确认部分永久空档 |
| `late-return-after-expiry` | 到期后的归还到达；归还被幂等接受并留痕，但空档不回填 |
| `lost-attempt-abandoned` | 崩溃丢失的申请被显式标记废弃，其签发编号成为空档 |
| `reservation-jump` | 跨步预领时对齐跳过的编号（从未属于任何人，`metrics.skipped` 单列） |

## 回放场景（`python -m numbering replay`）

| scenario | 说明 | 结果 |
|---|---|---|
| `applicant-crash` | 记录已到盘、回执未送达；重启后凭回执识别「已提交」，再显式废弃 | 2 个空档，来源 `lost-attempt-abandoned` |
| `applicant-crash-before-commit` | 记录未到盘；重启后同 `corr` 重提安全地拿到首个区间 | 无新增损失，来源 `unconfirmed-open` |
| `proxy-duplicate` | 代理把同一请求发三次 | 只签发一次，`repeated: true` |
| `late-return` | 到期后才归还 | 归还被记录为 `late`，空档来源 `late-return-after-expiry` |
| `audit-strict-order` | 审计租户倒序确认被拒 | `audit-order`，且不污染围栏 |

## 代码结构

| 文件 | 职责 |
|---|---|
| `numbering/service.py` | 纯状态机 `Allocator.apply(event)`；租约生命周期、审计围栏、空档归因 |
| `numbering/journal.py` | 追加日志、CRC、半行检测、坏尾截断 |
| `numbering/durable.py` | 日志优先提交、回执幂等、崩溃恢复、poisoned 语义 |
| `numbering/scenarios.py` | 可复现的场景脚本与账本 |
| `numbering/bench.py` | 吞吐与损失范围对比 |
| `numbering/__main__.py` | CLI：`replay` / `bench` / `report` / `demo` |
| `docs/design.md` | 设计取舍与不变式证明 |
| `examples/quickstart.py` | 最短端到端示例：两租户、崩溃、重复、晚到归还 |

## 边界与已知限制

- **单写者**：`DurableService` 假设单进程单写。多写者需要外部锁或把日志换成有并发控制的存储；状态机本身可安全演化为「每个租户一条日志」。
- **时间**：`expire` 用调用者传入的逻辑时间，不读墙钟，保证回放确定性。
- **`skipped` 与 `gaps` 不同**：跨步预领跳过的编号从未属于任何租约，`metrics.skipped` 单列；`gaps` 只统计已签发未确认的编号。
- **fsync 关闭时**的性能数字只用于比较策略，不代表生产落盘延迟；生产应保持 `fsync=True`（默认）。
