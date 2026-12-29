# 自动备份「执行经验」自动沉淀机制

> 适用对象：`pan115 backup run`（包内）与 WorkBuddy 应用内「115 网盘增量快照备份（8 小时）」
> 两条自动备份链路。本文是**机制说明**；实际经验条目见同目录
> `backup-experience.md`（检索视图）与 `backup-experience.jsonl`（结构化镜像）。

## 1. 解决什么问题

自动备份无人值守执行，上一轮出现的失败如果只留在 `last_run.json` / `runs.jsonl` 里，
下一轮会重复试错：同样的 `status=8/702`、同样的 OSS 域名错误、同样的签名错误被重新排查一遍。
本机制让**每次执行开始时自动消化上一轮（及此前尚未消化的所有已完成轮次）**，
把失败项、错误信息、原因判断、已验证的解决方案、适用范围固化为经验条目，
沉淀进技能，供后续执行直接参考。

## 2. 执行时机（关键）

```
每轮备份开始
  └─ ① 读取已完成轮次摘要（runs.jsonl / last_run.json + details/<run_id>.jsonl）
     └─ ② 只追加沉淀：新错误 -> 新经验条目；旧错误 -> 新复现记录
        └─ ③ 同步技能内镜像 + 重建检索视图
           └─ ④ 输出本轮「适用经验提示」（stderr / 结构化 brief）
              └─ ⑤ 进入原有备份流程（扫描→增量→限速→上传→状态提交）
```

- ①③④ 全部由确定性脚本完成，**不参与 LLM 逐文件判断**；
- ④ 的提示只是参考，**不会自动改变**上传、增量状态、限速或退出码；
- `--dry-run` 与 `--status` 不是一次备份执行，不触发沉淀；
- 沉淀失败（模块缺失、磁盘不可写、台账损坏）只告警，备份照常执行 —— 见 §6。

## 3. 经验条目字段（结构化 / 机器可读）

| 字段 | 含义 |
|---|---|
| `id` / `fingerprint` | 稳定编号 `E-0001`…；归一化错误签名的 SHA1 前 16 位，用于去重 |
| `failed_item` / `failed_items_sample` | 失败项（相对路径或 `<source:名称>`），最多 5 条样例 |
| `error_message` / `error_signature` | 原始错误信息；抹掉时间戳、长十六进制、绝对路径后的归一化签名 |
| `cause` / `cause_status` | 原因判断；结论状态为 `已确认` / `推断` / `待确认`，**不把猜测写成结论** |
| `solution` / `solution_verified` / `verification` | 已验证的解决方案；是否验证；验证依据（真实轮次 run_id 或离线自检断言） |
| `scope` | 适用范围：`implementations`（两条链路）/ `conditions` / `not_applicable` |
| `refs` | 关联 `backup-troubleshooting.md` 的稳定编号 `P-xx` |
| `action` | 下一轮应执行的复用动作（避免重复试错） |
| `evidence` / `first_run_id` / `first_seen_at` / `origin` | 追溯：轮次、时间、证据文件路径、来源实现 |
| `applicable` / `status` | 是否仍适用（已停用前链路不进入本轮提示）/ 条目状态 |

每次复现另写一条 occurrence：`id` / `experience_id` / `run_id` / `observed_at` /
`count` / `items` / `sources` / `error_message` / `evidence_path` / `context`。
累计次数由 occurrence **聚合计算**，绝不回写旧条目。

## 4. 只追加 / 增量累积 / 不覆盖历史

| 文件 | 位置 | 写入方式 |
|---|---|---|
| `ledger.jsonl` | `~/.pan115/backup/experience/`（可用 `PAN115_EXPERIENCE_DIR` 覆盖） | **只追加**，经验条目写入后不可变 |
| `occurrences.jsonl` | 同上 | **只追加**，一次复现一行 |
| `backup-experience.jsonl` | 技能 `references/` | **只追加**镜像（按 `(schema, id)` 补齐缺失行） |
| `backup-experience.md` | 技能 `references/` | 由上述并集**确定性派生**的检索视图（原子替换，历史不丢） |

- 规范化台账与技能内镜像**互为备份**：任一处被打包/同步换成旧版本，
  下一轮 `distill` 按 `(schema, id)` 把缺失行追加回来，且编号从并集继续递增，不重号、不丢史；
- 按 `(run_id, fingerprint)` 幂等：同一轮同一问题重复执行不会新增条目；
- 无失败轮次也写一条 `kind=clean` 的 occurrence，保证「哪些轮次已消化」可追溯；
- **中断轮次补漏**：未写回 `runs.jsonl` / `last_run.json` 但 `details/<run_id>.jsonl` 有失败行的轮次
  也会被消化，其 occurrence 的 `context.incomplete_run=1` 并附「终止原因待确认」说明，
  新条目的 `evidence.completeness=interrupted_run` 显式标注；`run.lock` 指向的存活轮次跳过，
  避免消化正在写入的日志。该类轮次仅使用逐文件明细，不臆造未记录的结论；
- **禁止**手工编辑、重排、截断或删除既有行；禁止给旧条目补计数字段；
- 打包分发时，技能内两个经验文件必须**从已安装技能目录取最新版本**，
  不要从仓库旧副本反向覆盖（见 `HANDOFF.md` 同步纪律）。

## 5. 命令

```bash
cd <本技能目录>/scripts
python -m pan115 backup experience list                     # 经验条目 + 累计出现次数
python -m pan115 backup experience show --id E-0001        # 单条全文 + 全部复现记录
python -m pan115 backup experience brief --origin snapshot-backup   # 本轮适用提示
python -m pan115 backup experience distill --state-dir <快照入口 state 目录>
python -m pan115 backup experience verify                  # 只追加不变量一致性校验
python -m pan115 backup selftest                          # 含 7 项经验沉淀离线断言
```

`list` / `show` / `brief` / `verify` 不触网、不写真实备份状态；`distill` 只追加台账。
`--store-dir` / `--skill-root` 可临时重定向（离线自检与演练用）。

## 6. 兼容性边界

1. **零改动**上传、增量状态、限速（≤1 QPS / 并发 1 / 1100 ms）、单实例锁与退出码映射；
2. 经验模块为标准库实现、无第三方依赖、无包内相对导入，独立快照入口以文件方式加载，
   不触发技能包其他模块导入；
3. 两条入口的沉淀调用均被 `try/except` 包裹：任何异常收敛为告警，
   `cmd_run` 的 D7 退出码纪律与独立入口的确定性退出码不变；
4. 不创建任何 OS 计划任务 / 自启项；不删除云端任何文件；不在真实账号制造频控；
5. 结论缺失时统一标「待确认」并保留原始错误与证据路径，人工定位后追加 `PATTERNS` 条目，
   不得自动把未验证猜测写成「已验证的解决方案」。

## 7. 与既有档案的关系

- `backup-troubleshooting.md` 的 `P-01`…`P-41` 是**人工整理、稳定编号**的根因档案；
- 本机制的经验条目是**每轮自动追加、带轮次追溯**的运行记录，通过 `refs` 指向 `P-xx`；
- 已验证解决方案目录 `PATTERNS`（`K-01`…`K-16`）从 `P-xx` 抽取结论与适用范围，
  未命中的新错误生成「待确认」条目，待人工定位后补入目录，形成闭环。
