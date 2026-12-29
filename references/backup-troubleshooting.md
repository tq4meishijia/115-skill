# 自动备份故障与处理经验档案（实测）

> 本文汇总 `pan115 backup` 与 WorkBuddy 应用内「8 小时增量快照备份」在**设计、编码、
> 离线自检、真实 115 账号联调**中遇到的全部问题与处理经验，
> 以及 **F 组：2026-11-08 18:25「WorkBuddy 定时任务首次自动化执行会话」及其 20:35 补充诊断**
> 的问题记录、验证结果与规避措施（分析对象经用户 20:58 确认）。
> 每条固定六要素：**问题现象 / 触发条件 / 影响范围 / 原因结论 / 处理结果 / 后续注意事项**；
> F 组另在「处理结果」内以 `验证结果` 显式标注验证数据，无数据即写「待确认」。
> 编号 `P-01`…`P-41` 为稳定检索键，供 SKILL.md 与其他 references 引用；增补新条目时只追加编号，不改旧编号。
> **每轮自动沉淀的运行记录**另见 `backup-experience.md` / `backup-experience.jsonl`（由 `pan115/backup/experience.py`
> 只追加生成，条目的 `refs` 回指本档案 `P-xx`）；机制与字段说明见 `backup-experience-guide.md`。
> 本档案是人工整理的根因结论，自动档案是带轮次追溯的复现记录，两者不互相覆盖。
> 来源：2026-11-07 ~ 11-08 工作区 `HANDOFF.md`、`.workbuddy/memory/` 两份日志、
> `snapshot-backup/.workbuddy/memory/automations/adeacba0-…/memory.md`（首次执行会话记忆）、
> `snapshot-backup/.workbuddy/memory/2026-11-08.md`（20:54 配置变更）、
> `snapshot-backup/state/{run.lock,last_run.json,runs.jsonl,details/*.jsonl}`、
> `snapshot-backup/backup_config.json`、automation prompt（`automation_update view`）、两套离线自检、
> 真实账号 `tq4meishijia` 的最小样本联调。
> **F 组只依据已有记录整理，不作推断；记录未写明处统一标「待确认」；会话记忆中的「推断」按原表述保留。**
> **非本组对象**：2026-11-07 的 FreeFileSync → CloudDrive2 → 115 链路（用户明确排除），
> 其原始记录仍见 `backup/backup-run.log` 与 `HANDOFF.md` 18:20 章节，本组不展开。
> **重复表述已合并**：SKILL.md「故障排查（备份）」「安全红线（备份追加）」、
> `backup-throttle.md` 的限频事实、`backup-design.md` 的参数约束中已有的同一结论，
> 统一并入本文对应编号（见索引「合并自」列），不再另立重复段落。
> 文中「独立执行入口」指工作区 `snapshot-backup/snapshot_backup.py`（**不在本技能分发包内**），
> 与包内 `pan115 backup` 子命令是两套并行实现，问题结论对两者通用。

## 0. 检索索引

| 编号 | 分组 | 关键词 | 合并自（原有表述） | 一句话结论 |
|---|---|---|---|---|
| P-01 | A 上传 | `status=8` `code=702` `sign_check` 空、秒传库命中 | — | 服务端拒绝直传，走「复制 + tar 打包」兜底 |
| P-02 | A 上传 | `SecondLevelDomainForbidden`、OSS 三级域名 | — | `https://{bucket}.{endpoint}/{object}`，签名不变 |
| P-03 | A 上传 | 重复读盘、`hash_file_smart`、大文件 | — | 上传阶段复用扫描期 SHA1/preid |
| P-04 | A 上传 | 兜底包过大、`pack_max_bytes` | — | 256 MiB 分卷，单卷失败不拖累整源 |
| P-05 | B 目录 | `folder_info_by_path`、`APIError`、ensure_dir | — | 路径查询 → mkdir → 目录清单三层兜底 |
| P-06 | B 目录 | 空快照目录、失败轮、历史保留 | SKILL.md 范围边界 | 云端只建不删，完整性看状态不看目录 |
| P-07 | B 目录 | 源嵌套、`xwechat_files`、状态自引用 | — | 顶层排除嵌套源与状态目录 |
| P-08 | C 调度 | 首轮 >8 h、重叠触发、`exit_code=2` | SKILL.md 退出码表 | 单实例锁跳过属正常，不中断进程 |
| P-09 | C 状态 | 失败不提交状态、漏备、原子替换 | SKILL.md 保留策略 | 源零失败才提交，否则下轮重扫 |
| P-10 | C 状态 | `state.jsonl` 畸形行、journal 撕裂 | SKILL.md 故障排查（备份） | 非末尾畸形行报错退出，仅末行丢弃 |
| P-11 | C 状态 | `lock_conflict`、陈旧锁、SKIPPED | SKILL.md 故障排查（备份） | 持有者才释放，stale 阈值大于最坏耗时 |
| P-12 | C 状态 | `AuthError` 误报熔断、退出码冲突 | SKILL.md 退出码表 | 子命令内部捕获全部异常并显式映射 |
| P-13 | C 限速 | `770004` `406`、封控 2–4 天、非 429 | backup-throttle.md、SKILL.md 红线 | governor 补识别业务码，立即停本轮 |
| P-14 | C 限速 | 令牌桶 + 节拍器取 max | HANDOFF 关键坑 | 两个限速机制合并为一次 sleep |
| P-15 | C 限速 | OSS 直传不占 QPS | HANDOFF 关键坑 | 只统计 `/open/` 请求为 `N_api` |
| P-16 | C 限速 | 「平台 2 QPS」工程假设 | backup-throttle.md、backup-design.md | 官方未公开任何 QPS 数值 |
| P-17 | C 状态 | 只留最新版 ≠ 删云端 | SKILL.md 保留策略、HANDOFF | 不存版本链，绝不物理删除 |
| P-18 | D 缺陷 | SKIPPED 误删他人锁、`owned` | HANDOFF Phase 3 缺陷清单 | 只有持有者能释放锁 |
| P-19 | D 缺陷 | Windows 锁 fd、`PermissionError` | HANDOFF Phase 3 缺陷清单 | 写锁即关句柄 |
| P-20 | D 缺陷 | `ThrottleSignal` 被吞 | HANDOFF Phase 3 缺陷清单 | 频控信号必须冒泡 |
| P-21 | D 缺陷 | RAMP 观察窗秒数恒 0 | HANDOFF Phase 3 缺陷清单 | 累计真实经过时间 |
| P-22 | D 缺陷 | `Unit` 缺 `mtime_ns` | HANDOFF Phase 3 缺陷清单 | 增量判定最小元数据集合 |
| P-23 | D 缺陷 | `build_pack` preid、tar 成员排序 | HANDOFF Phase 3 缺陷清单 | 一次读盘 + 成员有序 + header 归一 |
| P-24 | D 缺陷 | 自检断言假阴性 | — | 先区分实现缺陷与断言缺陷 |
| P-25 | D 缺陷 | `_pan115_modules(None)`、路径依赖 | — | 绝对路径 + 三级导入兜底 |
| P-26 | D 缺陷 | `except BaseException` 吞中断 | — | 失败隔离只针对业务异常 |
| P-27 | E 纪律 | `automation_update`、OS 自启项禁止 | backup-scheduling.md、SKILL.md 红线 | 定时任务只在 WorkBuddy 应用内创建 |
| P-28 | E 纪律 | 离线故障注入、禁止真实账号制造频控 | SKILL.md 红线、backup-throttle.md | 真实账号只做小样本正常路径验证 |
| P-29 | E 纪律 | 三处同步、不改包源码、实例级覆盖 | HANDOFF 同步纪律 | 修复落在独立入口，包源码零改动 |
| P-30 | F 首轮 | 18:25 首次自动化执行、10 分钟超时转后台、`HbW3gZ` | — | 会话内拿不到摘要，只报「运行中」，不臆造数值 |
| P-31 | F 中断 | 19:43:06 日志停止、pid 23252 消失、`run.lock` 残留 | — | 外部强制终止；摘要与状态未落盘，勿拿 18:18 历史值冒充当轮结果 |
| P-32 | F 结构 | 跨调度周期长跑不成立、首轮反复中断重试 | P-08（首轮跨调度） | 用持续存活终端跑完整轮；不提 QPS、不写自启项 |
| P-33 | F 上传 | `members=0`、`pack_fallback` 无 `kind=pack` 记录 | P-01（兜底通道） | 判断兜底生效看 pack 上传记录；成因待确认 |
| P-34 | F 上传 | OSS `SignatureDoesNotMatch` / `CallbackFailed` | — | 记全 API 名与错误码；根因待确认，勿混同 P-02 |
| P-35 | F 配置 | 20:54 停用工作区源、旧配置轮次 `a4ada159d4e1` | P-07（源清单） | 先看 `started_at` 与配置变更时间，勿误报配置未生效 |
| P-36 | F 纪律 | 不臆造数值、不改配置 / 不提 QPS / 不自动重授权 | P-27、P-12、P-28 | 摘要是上一轮快照，不是当前运行态 |
| P-37 | F 调度 | prompt 自包含、退出码 0/1/2/3/4、`cwds` | P-27 | 绝对路径与退出码动作写进 prompt；改源清单同步 prompt |
| P-38 | F 运行态 | `run.lock` / `details/*.jsonl` / `last_run.json` 三者分工 | P-08、P-11 | 判运行中用锁 + 明细，不用摘要 |
| P-39 | G 上传 | OSS 分片回调 `code=10002 校验文件失败` | P-34（部分现象） | OSS 分片合并无整文件 `x-oss-hash-sha1`；包内统一改流式 PutObject，勿再放大 part-size |
| P-40 | G 上传 | OSS `SignatureDoesNotMatch`（含历史 E-0005）与三级域名固化 | P-02、P-29、P-34 | 空子资源 `?uploads` 与 Complete `Content-Type` 入签已修进包内 `oss.py` |
| P-41 | G 目录/CLI | Git Bash `ls /` 报 `code=430004`；回调 `file_id=None` | — | MSYS 把 `/` 改写为本地 Git 根，已自动还原；回调嵌套 `data` 的 ID 已提升顶层 |

## A. 上传链路（真实账号联调实测，2026-11-08）

### P-01 `upload_init` 返回 `status=8 / code=702` 却无任何上传凭证

- **问题现象**：首次真实联调 Videos 源，3 个新增文件全部失败、该源 `status=failed` / `state_committed=false`；逐文件日志两条 `UploadError: 二次校验缺少 sign_check：{'status': 8, 'code': 702, 'pick_code': '', 'target': '', 'bucket': '', 'object': '', 'callback': [], 'sign_key': '', 'sign_check': '', 'file_id': ''}`。
- **触发条件**：文件内容命中 115 秒传库但服务端不允许秒传。实测 `Videos/desktop.ini` 与其 `Captures/` 副本（504 B，SHA1 `10BCE7EA45077C0BAAB055E0602EEF787DBA735E`，preid 同值）稳定复现；随机内容探针 100 B / 504 B / 1 KiB / 64 KiB / 1 MiB（含**同名** `desktop.ini`）全部返回 `status=1, code=0` 且带 `pick_code` / `bucket=fhnfile` / `object` / `callback`，故与文件名、大小无关，与内容命中相关。`topupload=1`、空 `preid` 均无效；带伪 `sign_key/sign_val` 返回 `code=413 网络异常`；`upload_resume` 返回 `code=1001 参数错误`，均不能绕过。
- **影响范围**：所有命中该响应形态的文件。若不处理，所在源整轮失败 → 该源状态不提交 → 每轮重扫重传，备份永远无法收敛。包内 `api/upload.py::upload_file` 对 `status in (6,7,8)` 无条件执行 `sign_check.split("-")`，空值即抛错；`backup/uploader.py::prepare` 虽容忍空 `sign_check`，随后 `normalize_callback` 因 `callback=[]` 仍失败。
- **原因结论**：服务端对「秒传库命中但不允许秒传」的文件返回二次校验状态，却不给 `sign_check` / `sign_key` 与 OSS 凭证。cpan115 文档的判定条件是 `(status in {6,7,8} or code in {700,701,702}) and sign_check and sign_key` —— 两字段必须**同时存在**才触发自动签名；缺字段时按标准流程继续真实上传，而此处同样无 `bucket/object`，故任何「按标准流程直传」的实现都会失败。既有 `backup` 子包默认 `exclude_globs` 含 `desktop.ini`（见 `backup-design.md` §2 A），且此前从未在真实账号跑过首轮，缺陷一直未暴露。
- **处理结果**：独立执行入口抛专用异常 `NeedPackFallback`，与「本地被占用读不到」的文件共用兜底通道：复制到项目 `staging/<源名>/<快照ID>/<原相对路径>` → 打成 tar（成员名即原有相对层级，包内附 `__占用文件清单.json` 记录 `rel_path/size/mtime_ns/sha1/reason`）→ 上传至快照目录 `__打包文件__/pack-<快照ID>[-NNN].tar`。真实复验：Videos 首轮 `new=3, uploaded=2, failed=0, state_committed=true`（`sync.ffs_lock` 直传 + 2 个 `desktop.ini` 合并为 1 个 10240 B tar）；第二轮 `unchanged=3, uploaded=0`。
- **后续注意事项**：① 不要把 `status=8` 一律当秒传成功或普通失败，先检查 `sign_check`/`sign_key` 与 `bucket/object/callback` 是否齐全；② 兜底包内容不在云端逐文件层级，恢复需解 tar 并按清单还原；③ 诊断此类问题用随机内容探针区分「内容命中」与「文件名/大小」，不要在真实账号反复制造同一请求；④ 若日后把该修复移入 `api/upload.py`，须保留「缺凭证 → 兜底」分支并同步移除独立入口的对应逻辑。

### P-02 OSS 直传报 `SecondLevelDomainForbidden`

- **问题现象**：`OSS PutObject 失败 [SecondLevelDomainForbidden]: The bucket you are attempting to access must be addressed using OSS third level domain.`
- **触发条件**：任何未秒传命中、需要真实 OSS 传输的文件（实测 `sync.ffs_lock` 107 B）；`GET /open/upload/get_token` 返回的 `endpoint` 是二级域名，而 `oss.py::OssUploader._url` 拼成 `https://{endpoint}/{bucket}/{object}`。
- **影响范围**：几乎所有需要真实传输的文件；不修复则备份整体不可用。
- **原因结论**：阿里云 OSS 要求三级域名 `https://{bucket}.{endpoint}/{object}`；`CanonicalizedResource` 仍是 `/{bucket}/{object}`，OSS V1 签名逻辑无需改动。
- **处理结果**：在独立入口的 `Cloud115` 实例上用 `types.MethodType` 覆盖 `oss._url`：`urlsplit` 取 netloc，不以 `bucket.` 开头则插入前缀，路径只保留 `object_key`，query 原样追加。**包源码零改动**。真实复验 `sync.ffs_lock` 上传成功、云端可读（107 B）。
- **后续注意事项**：① 分片上传的 `?uploads`、`?partNumber=&uploadId=` 子资源同样经该函数，已覆盖；② `host.startswith(bucket + ".")` 判断避免 endpoint 已含 bucket 时重复加前缀；③ STS 凭证在实例内缓存 1200 s 以减少 `/open/upload/get_token` 请求；`SecurityTokenExpired` 时 `OssUploader` 内部自行刷新，该刷新也经节拍器、计入 QPS；④ 若日后修改 `oss.py` 的 URL 构造，须同步移除本覆盖并重跑两套自检。

### P-03 上传阶段重复计算整文件 SHA1（大文件二次读盘）

- **问题现象**：上传阶段若重新计算整文件 SHA1，1.8 GiB 级文件要读两遍。
- **触发条件**：直接调用高层 `UploadAPI.upload_file`（内部自行 `hash_file_smart`），而扫描 / 增量判定阶段已算过 `fileid` / `preid`。
- **影响范围**：首轮约 13.2 GiB / 35,279 文件，读盘量与时延近似翻倍。
- **原因结论**：高层上传方法不接收外部哈希；包内 `backup/uploader.py` 已采用「扫描期 hash 复用」，但未走该编排的入口没有。
- **处理结果**：独立入口 `Cloud115.upload` 复用扫描期 `sha1/preid/size`，仅在未提供时才重新读盘；二次校验 `_sha1_range` 仍按需读指定区间；兜底 tar 用一次读盘同时算整包 SHA1 与 preid。
- **后续注意事项**：复用 hash 的前提是扫描后文件未被并发改写；若改写导致 init 与实际内容不符，会被记为单文件失败、该源状态不提交、下轮重试（安全方向，见 P-09）。

### P-04 兜底打包单包过大

- **问题现象**：初版把所有兜底文件打成一个 tar；若兜底文件很多，单包可达数 GiB，staging 副本占大量磁盘，一次上传失败即拖累整个源。
- **触发条件**：某源大量文件走 P-01 / 占用文件兜底通道（如 Desktop 14,572 文件）。
- **影响范围**：磁盘峰值占用、单上传单元风险集中；115 OSS 单文件限制 < 5 GiB。
- **原因结论**：无大小上限的聚合把全部风险压在一个上传单元。
- **处理结果**：按累计 `staged_size` 分卷，配置 `pack_max_bytes = 268435456`（256 MiB）；每卷独立命名 `pack-<快照ID>-NNN.tar`、独立上传、独立记日志，成功后删除本地 tar 与 staging 副本。离线自检以 `pack_max_bytes=1` 断言生成 2 个包且该源仍 `state_committed=true`（28/28 通过）。
- **后续注意事项**：单文件本身超过上限仍单独成包；接近 5 GiB 时应另设硬上限并显式记失败，不要静默截断；分卷带序号，恢复时按包内清单合并。

## B. 云端目录、快照与源清单

### P-05 `folder_info_by_path` 对不存在目录的异常歧义

- **问题现象**：自动创建缺失目标路径时，该端点可能抛 `ObjectNotFoundError` 或 `APIError`，只捕获前者会导致 `ensure_dir` 失败。
- **触发条件**：首次运行（目标路径必然缺失），或端点对不存在路径返回 `state=false` 业务错误而非空 `data`。
- **影响范围**：所有新建快照目录与子目录；失败则该源整轮失败。
- **原因结论**：`fs.py::_normalize_folder_info` 只在 `client.request` 判定 `state=true` 后才把空 `data` 规范化为 `ObjectNotFoundError`；若返回 `state=false`，`client.request` 先抛 `APIError`，到不了规范化。
- **处理结果**：`ensure_dir` 三层兜底 —— 路径查询 → `fs.mkdir(parent, name)` → `fs.iter_list(parent)` 按名找 cid；本轮用 `_cids` 缓存减少请求；拿不到 cid 显式抛错，**绝不**退化为空索引或根目录 `0`。真实复验 `/自动备份/ReLink信息终端/Videos/<快照ID>` 四级（含中文设备名）全部创建成功。
- **后续注意事项**：① 不要把 `APIError` 一律当「目录不存在」（可能是频控 / 授权，见 P-12、P-13）；② 缓存仅本轮有效，跨轮必须重查；③ 每一级可能产生 1–3 次 `/open/` 请求，计入 ≤1 QPS 预算。

### P-06 失败轮留下的空快照目录与历史保留

- **问题现象**：首次真实联调（3 文件全失败）仍创建了快照目录；修复后云端并存 3 个 Videos 快照目录，其中 1 个为空。
- **触发条件**：「每次执行都为每个源新建本次快照目录」与「失败不回滚云端」同时成立。
- **影响范围**：云端出现无内容的历史快照目录；不影响后续备份正确性。
- **原因结论**：先建目录后上传的顺序，叠加「历史快照完整保留且不覆盖、云端绝不删」的硬要求。
- **处理结果**：按用户要求保留；脚本不含任何 delete 调用；在 HANDOFF 与交付报告中标注该空目录来源。
- **后续注意事项**：审计时以 `state/runs.jsonl` 的 `status` / `state_committed` 判断快照是否完整，**不能仅凭目录存在判断**；如需清理必须人工逐项确认，脚本不提供自动清理。

### P-07 源目录嵌套与状态目录自引用

- **问题现象**：状态文件与 staging 副本若位于某个备份源内部，每轮都会变成「新增 / 变更」，形成无限增量；两个源互为父子时会重复上传同一批数据。
- **触发条件**：工作区源 `2026-11-07-17-22-57` 包含 `snapshot-backup/state` 与 `staging`；新版微信目录 `Documents/xwechat_files`（5.1 GiB / 20,444 文件）嵌套在 `Documents` 内，而两者都是独立源。
- **影响范围**：备份体积、API 请求数、状态文件膨胀。
- **原因结论**：源清单未做嵌套检测，状态 / 暂存目录未隔离到源之外。
- **处理结果**：工作区源配 `exclude_rel_dirs: ["snapshot-backup"]`；`Documents` 源配 `exclude_rel_dirs: ["xwechat_files"]`；`scan_source` 在 `os.walk` 中按顶层目录名修剪。全源扫描复核：35,279 文件 / 13,532 MiB、5 源 0 错误。
- **后续注意事项**：新增源必须检查是否与其他源互为父子；状态目录优先放在所有源之外；排除规则按「顶层相对目录名」匹配，改动前确认不会误伤深层同名子目录。

## C. 增量状态、调度与限速

### P-08 首轮全量耗时超过 8 小时调度间隔

- **问题现象**：首轮 35,279 文件 / 13.2 GiB，按 ≤1 QPS 预计 10 小时以上，跨越 1–2 个调度周期。
- **触发条件**：状态为空（全为 new）＋ 逐文件保持原有层级（不聚合）＋ 每个文件至少 1 次 `POST /open/upload/init`（最小间隔 1100 ms）。
- **影响范围**：调度被单实例锁跳过直至首轮结束；期间各源状态仍按源独立提交，不因整体耗时回滚。
- **原因结论**：请求数与文件数线性相关。包内 `backup` 子包用小文件 tar 聚合把请求数降到随包数增长，但会破坏「按源目录原有层级存放」的要求，本次用户明确要求逐文件层级。
- **处理结果**：单实例锁 `run.lock`（pid 存活检测 + `lock_stale_after_s=108000` / 30 h），重叠触发 `exit_code=2` 跳过；automation prompt 明确写明「首轮可能持续数小时、不要中断进程、跳过属正常」；**未放宽 QPS**。
- **后续注意事项**：① 不要把 `exit_code=2` 当故障；② `stale_lock_after_s` 必须大于最坏耗时，否则运行中会被误接管；③ 若要压进 8 h 内必须放宽速率或改用聚合，需用户明确授权，现行红线是 ≤1 QPS（P-16）。

### P-09 失败源不提交状态（避免漏备）

- **问题现象 / 风险**：执行中途失败若仍推进增量状态，后续轮次会认为文件已备份，造成永久漏备。
- **触发条件**：任一文件上传失败、扫描出错、频控 / 授权异常、兜底包失败。
- **影响范围**：该源后续所有轮次。
- **原因结论**：增量状态是「已成功备份」的凭据，必须在成功之后才写。
- **处理结果**：每个源独立 `state/<源名>.state.json`；仅当该源本轮 `failures=[]`、`scan_errors=[]`、`fatal=""` 时才以 `.tmp + os.replace` 原子提交；否则整个源状态保持不变，下轮重新扫描。离线自检固化两条断言：「失败轮状态文件字节不变」「下轮重新备份上次失败文件」。
- **后续注意事项**：① 不要按「已成功文件」部分提交，用户语义是「对应源备份成功后才更新」；② 状态文件损坏按空状态全量重备（安全方向）；③ 快速比对用 `(size, mtime_ns)`，仅未命中 / 元数据变化才读盘算 SHA1，SHA1 相同只更新元数据不重传。

### P-10 状态日志畸形行

- **问题现象**：`state.jsonl` 出现**非末尾**畸形行时显式报错退出 1。
- **触发条件**：进程写 journal 中途被杀、磁盘异常。
- **影响范围**：状态可信度；若静默跳过会误判文件已上传。
- **原因结论**：追加式 journal 是幂等凭据，损坏不可降级为「空索引」。
- **处理结果**：非末尾畸形行报错退出；仅末行撕裂自动丢弃并记 warning。独立入口改用「每源独立 state 快照 + 原子替换」，从结构上规避追加日志撕裂。
- **后续注意事项**：检查 `state.jsonl` 时保留现场副本再修；不要在真实账号上「重跑一遍看看」。

### P-11 `lock_conflict` 与陈旧锁

- **问题现象**：已有存活实例时第二实例写 `lock_conflict` 并退出 4（包内 backup 子命令）/ 2（独立快照入口）；上次进程被强杀留下陈旧锁需接管。
- **触发条件**：调度间隔小于单次耗时、手工与定时并发、进程被强杀。
- **影响范围**：并发写状态与重复上传。
- **原因结论**：定时任务每次是全新会话、无内存状态，不能依赖调度器保证不重叠。
- **处理结果**：包内 `RunLock` 用 `owned` 标志（见 P-18）与写完即关 fd（见 P-19）；独立入口 `run.lock` 记录 `pid/run_id/epoch`，`_pid_alive` 用 `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` 判定，30 h stale 兜底。
- **后续注意事项**：① 跳过属正常，不重试；② stale 阈值必须大于最坏耗时；③ 锁释放只能由持有者执行。

### P-12 授权失效被顶层误报成熔断

- **问题现象**：备份子命令的 `AuthError` 若冒泡到顶层 `cli.main()`，会被映射成退出码 3（熔断），把授权失效误报成频控。
- **触发条件**：token 失效且刷新失败时，异常从子命令内部逸出。
- **影响范围**：定时任务会话按错误码采取错误动作（等下一周期而不是提示人工扫码）。
- **原因结论**：顶层 `main()` 的 `AuthError → 3` 与备份子命令自身的退出码表冲突。
- **处理结果**：`backup/cli.py::dispatch` / `cmd_run` 内部捕获**全部**异常并显式返回退出码（D7 铁律）；独立入口在单文件捕获处用 `_fatal_of(exc)` 识别 `AuthError` / `AUTH_REQUIRED` 并置 `fatal=auth_required`、`break` 停止该源后续请求，`execute` 汇总为 `exit_code=3`。
- **后续注意事项**：新增子命令必须自带异常映射；授权失效**禁止自动重授权、禁止扫码、禁止重试**，只提示人工 `python -m pan115 auth quicklogin`。

### P-13 真实限流是业务码而非 HTTP 429

- **问题现象**：限流主要表现为业务码 `770004 访问频率过高` / `406 已达到当前访问上限`，**而非 HTTP 429**；触发后封控可达 2–4 天。
- **触发条件**：请求速率触发服务端业务限流。
- **影响范围**：账号级封控，期间全部备份失败。
- **原因结论**：`client.py` 的 `RETRYABLE_HTTP=(429,500,502,503,504)` 只认 HTTP 429；业务码会被当确定性 `APIError`，既不冷却也会继续打请求。
- **处理结果**：`backup/governor.py` 在 governor 层捕获 `APIError` 按业务码补识别 → COOLDOWN 300 s 起、失败翻倍封顶 3600 s → 0.5 QPS 单发探测 ×5 轮 → RAMP `[0.5,0.7,0.9,1.0]` → 连续 3 轮失败 TRIPPED（退出 3）；独立入口同样把 `770004/406` 识别为 fatal 并停止该源后续请求。完整事实、置信度与状态机见 `references/backup-throttle.md`。
- **后续注意事项**：① **其他子命令仍不识别 770004/406**，若全 skill 统一治理需扩展 `client.py` 并重跑验收；② 遇频控不得提高并发或速率硬冲；③ 验收一律离线故障注入，禁止在真实账号制造频控（P-28）。

### P-14 令牌桶与节拍器必须取 max 合并

- **问题现象**：把令牌桶 `acquire()` 与 1100 ms 最小间隔 `sleep()` 串联，相邻请求间隔翻倍到约 2 s。
- **触发条件**：同时启用两种限速机制。
- **影响范围**：平均间隔越出 [1.0, 1.2] s 判据上限，备份耗时无谓加倍。
- **原因结论**：两个机制都在做「等待」，串联即累加。
- **处理结果**：`backup/pacing.py::Pacer` 继承 `TokenBucket`、只覆盖 `acquire()`，两个约束**取 max 合并为一次 sleep**；独立入口同样用单个 `Pacer(1.1)` 替换 `client._limiter`，使 L1 重试、token 刷新回放、二次校验重发全部经同一节拍器。
- **后续注意事项**：`api_max_qps > 1.0`、`api_concurrency != 1`、`token_bucket_capacity != 1` 一律报错退出，**不静默钳制**。

### P-15 OSS 直传不占 ≤1 QPS 预算

- **问题现象 / 结论**：OSS 直传（`put_object` / `multipart_upload`）直接请求阿里云，不经 `proapi.115.com`，不占 `/open/` 的 1 QPS 预算。
- **触发条件**：真实上传阶段。
- **影响范围**：这是低速 API 下仍能备完 13.2 GiB 的依据，也是「限速只统计 `/open/` 请求」的正确口径。
- **原因结论**：速率红线针对 115 开放平台网关，而非阿里云 OSS 对象存储。
- **处理结果**：`N_api` / `peak_qps` 只统计 `/open/` 请求；OSS 传输可用有界线程池（`oss_upload_concurrency`）并行而不突破红线。
- **后续注意事项**：不要把 OSS 请求计入 `peak_qps` 判据；但 `upload/init`、`get_token`、`folder/get_info`、`folder/add` 仍是 `/open/` 请求，必须计入。

### P-16 「平台 2 QPS」是工程假设，不是官方值

- **问题现象**：文档、注释、验收说明容易把 2 QPS 写成官方公布值。
- **触发条件**：撰写设计文档或速率相关说明时。
- **影响范围**：误导后续速率决策，可能突破红线。
- **原因结论**：官方开发者协议 5.10 只声明「会单方面制定及实施服务使用限制措施，包括可能发出的请求数量限制」，**未公开任何 QPS / 每分钟 / 每日数值**，也未定义 HTTP 429 或 `Retry-After`；「2 QPS」是用户设定的工程假设，本功能实现锁死 **≤1 QPS**。
- **处理结果**：`backup-throttle.md`（含来源置信度表）、`backup-design.md`、SKILL.md 均标注来源性质；`settings.py::_validate` 对红线越界抛 `ConfigError`。
- **后续注意事项**：数值需人工随实测更新；提速只允许通过「减少合法请求次数」（状态跳过 / 秒传 / 聚合）实现，禁止多账号、代理池、伪装请求来源。

### P-17 「只留最新版」不等于删除云端文件

- **问题现象**：易把 `keep_policy=latest_only_no_expiry` 理解成「删除旧文件」。
- **触发条件**：配置变更、云端对账、误读设计文档。
- **影响范围**：误删云端历史文件，不可逆。
- **原因结论**：「只留最新版」= **不保存版本链**，不是物理删除；同名不同内容用内容 SHA1 派生的版本化命名 `{stem}.{sha1_8}{suffix}`，恢复按状态文件映射取最新版。
- **处理结果**：`delete_propagation=false` 硬校验、脚本无 delete 调用；独立快照入口按「每次新建唯一快照目录、历史完整保留且不覆盖」组织，同样不删。
- **后续注意事项**：云端集合 diff=∅ 的判据只适用于「无变更的重复触发」场景；任何清理需求必须人工逐项确认。

## D. 实现期缺陷（均已固化为离线自检断言）

### P-18 SKIPPED 实例误删他人存活锁

- **问题现象**：第二实例 SKIPPED 时 `finally: release()` 删掉仍存活实例的锁文件，第三实例得以并发进入。
- **触发条件**：已有实例运行期间再次触发。
- **影响范围**：单实例互斥失效、状态竞争。
- **原因结论**：`release()` 未区分是否持有锁。
- **处理结果**：`RunLock` 加 `owned` 标志，只有 `acquire()` 成功者才释放；固化为自检断言。
- **后续注意事项**：任何锁实现都要有持有者判定，不能在 `finally` 里无条件删文件。

### P-19 Windows 锁 fd 未关闭导致 `unlink` 失败

- **问题现象**：写锁后未关闭 fd，`unlink` 抛 `PermissionError`。
- **触发条件**：Windows 文件句柄未释放时删除锁文件。
- **影响范围**：锁无法清理，后续轮次全部 SKIPPED。
- **原因结论**：Windows 不允许删除仍被打开的句柄对应的文件。
- **处理结果**：`os.fdopen` 写完即关；独立入口用 `with os.fdopen(fd, "w")` 保证关闭。
- **后续注意事项**：Windows 上所有「写后即删」的临时文件都要显式关闭句柄。

### P-20 `ThrottleSignal` 被单元级 except 吞成普通失败

- **问题现象**：频控信号被单元级 `except Exception` 当作普通单文件失败，本轮继续对其他文件发请求。
- **触发条件**：`upload/init` 返回频控业务码（见 P-13）。
- **影响范围**：冷却期内持续请求可能加重封控。
- **原因结论**：单元级失败隔离与全局熔断信号未区分。
- **处理结果**：`_abort_signals(e)` 让 `ThrottleSignal` / `BackupTripped` 冒泡到主流程；独立入口用 `_fatal_of` + `break` 停止该源后续请求。
- **后续注意事项**：新增 `except Exception` 前先声明哪些信号必须冒泡。

### P-21 Governor RAMP 观察窗秒数恒 0，永不升档

- **问题现象**：恢复后长期停在 0.5 QPS，档位不上升。
- **触发条件**：`observe(1, 0.0)` 用累计秒数判断，秒数恒 0。
- **影响范围**：恢复后吞吐不达标、备份耗时长。
- **原因结论**：观察窗未累计真实经过时间。
- **处理结果**：改为累计 `time.monotonic()` 差值；固化自检断言。
- **后续注意事项**：RAMP「≥20 请求且 ≥60 s」两个判据都要用真实时钟。

### P-22 `Unit` 缺 `mtime_ns` 导致每轮重算哈希

- **问题现象**：增量轮次每轮重算全部文件哈希。
- **触发条件**：`Unit` 未携带 `mtime_ns`，状态快速比对失效。
- **影响范围**：读盘量、增量轮次耗时。
- **原因结论**：数据结构缺字段。
- **处理结果**：`Unit` 补齐 `mtime_ns`；独立入口 `Entry` 同样记录 `(size, mtime_ns, sha1)`。
- **后续注意事项**：增量判定的最小元数据集合是 size + mtime_ns + sha1，缺一即退化为全量哈希。

### P-23 `build_pack` preid 占位逻辑错误与 tar 成员未排序

- **问题现象**：相同输入两次构建的包 SHA1 不一致，秒传 / 去重失效。
- **触发条件**：小文件确定性聚合打包。
- **影响范围**：幂等性、确定性、重复上传。
- **原因结论**：`preid` 流式占位与写入顺序不一致，成员顺序不稳定。
- **处理结果**：收敛为一次读盘、成员按 `rel_path` 排序、tar header 归一（mtime=0 / uid=gid=0 / mode=0644 / GNU_FORMAT），包内附确定性 manifest；独立入口兜底包同样成员有序。
- **后续注意事项**：不压缩（保住「内容不变 → SHA1 不变」）；每次改打包逻辑都要跑「相同输入两次 SHA1 相同」断言。

### P-24 自检断言假阴性（时间前缀含 `-`）

- **问题现象**：`SELFTEST 22/23`，失败项「快照 ID 时间前缀可排序」，但实现无误。
- **触发条件**：断言用 `ids[0][:15].isdigit()`，而 ID 形如 `20261108-180000-xxxxxx`，前 15 位含 `-`。
- **影响范围**：自检可信度，非备份逻辑。
- **原因结论**：断言把「可排序时间前缀」错误实现为「纯数字」。
- **处理结果**：改为 `prefix[:8].isdigit() and prefix[8] == "-" and prefix[9:].isdigit()`；复跑 23/23，后续扩充到 **28/28**。
- **后续注意事项**：自检失败先区分实现缺陷与断言缺陷，不要直接改实现；断言要写清被验证的性质。

### P-25 导入路径兜底崩溃与独立脚本路径依赖

- **问题现象**：离线自检报 `TypeError: 'NoneType' object is not subscriptable`，连带所有源被判 `error`。
- **触发条件**：`hash_local` 首次 `from pan115... import` 失败后调用 `_pan115_modules(None)`，函数内直接 `cfg["pan115_scripts_dir"]`；且独立脚本不能假设 cwd 或 PYTHONPATH 已设置。
- **影响范围**：独立脚本首次运行、离线自检。
- **原因结论**：未处理 `cfg=None`；定时任务每次是全新会话，相对路径不可用。
- **处理结果**：改为 `(cfg or {}).get(...)` + `PAN115_SCRIPTS_DIR` 环境变量 + `FALLBACK_SCRIPTS` 三级；`hash_local` / `_fatal_of` 改为「先试导入，失败再插入路径」；配置中写死 `pan115_scripts_dir` 绝对路径。
- **后续注意事项**：定时任务 prompt、`cwds`、配置里的路径全部使用绝对路径；不要用当前工作目录推导。

### P-26 `except BaseException` 吞掉中断信号

- **问题现象**：初版单文件 / 单源捕获用 `except BaseException`，会吞掉 `KeyboardInterrupt` / `SystemExit`。
- **触发条件**：长耗时首轮中人工 Ctrl+C。
- **影响范围**：进程无法中断。
- **原因结论**：为「失败隔离」过度放宽捕获范围。
- **处理结果**：统一收敛为 `except Exception`。
- **后续注意事项**：失败隔离只针对业务异常；控制流信号必须放行。

## E. 工程纪律

### P-27 定时任务只在 WorkBuddy 应用内创建

- **问题现象 / 约束**：定时任务**只能**由应用内 `automation_update` 创建；本机 `schtasks.exe`、`wscript.exe` 被安全策略拦截，Startup 文件夹写入被拒。
- **触发条件**：需要按 8 小时 / 每日持续调度，或「配置好服务」类请求。
- **影响范围**：系统级改动纪律；用户明确禁止开机启动 / 自启项。
- **原因结论**：用户长期纪律：不写 Startup 文件夹、Run 注册表、计划任务；需要常驻只提供手动启动脚本。
- **处理结果**：本次创建 automation `adeacba0-4462-4469-ae79-82e9822d6439`，`status=ACTIVE`、`scheduleType=recurring`、`rrule=FREQ=HOURLY;INTERVAL=8`、`cwds` 为脚本目录绝对路径、`prompt` 自包含（绝对路径 + 退出码动作 + 禁止项），`nextRunAt=2026-11-09 02:16:48+08:00`；模板见 `references/backup-scheduling.md`。
- **后续注意事项**：① 定时任务会话只做「唤起执行入口 + 读 `last_run.json` 摘要 + 汇报 / 告警」，LLM 不参与逐文件判断；② 摘要不可解析时贴日志尾部并标注「摘要不可解析」，不臆造数值；③ 需要常驻只提供手动启动脚本，不写任何 OS 自启项。

### P-28 验收一律离线故障注入

- **问题现象 / 约束**：频控、退避、恢复、失败隔离的验证必须用离线故障注入。
- **触发条件**：任何验收、自检、故障复现。
- **影响范围**：真实账号安全（社区实测封控 2–4 天，见 P-13）。
- **原因结论**：在真实账号制造 429 / 770004 / 406 会造成账号级封控。
- **处理结果**：包内 `selftest` **20/20**、`backup selftest` **25/25**（FakeClient + 可注入 sleeper）；独立入口 `--selftest` **28/28**（MockCloud 注入 `fail_rel` / `reject_rel`、`pack_max_bytes=1` 分卷）；分发包解压位置复跑同样 20/20 与 25/25。真实账号只做正常路径的最小样本验证（Videos 源 3 文件、107 B 直传 + 10 KiB 兜底包）。
- **后续注意事项**：① 新增用例优先做成可注入的离线断言；真实账号验证只用小样本、低峰、不制造频控；② SKILL.md 速查表与「快速上手」中的「`backup selftest`（22 项）」为旧值，实测 **25 项**，本次按「不改动无关条目」约束未改，建议后续单独订正。

### P-29 三处同步与「不改包源码」的修复边界

- **问题现象 / 约束**：技能代码 / 文档改动需同步仓库 `115-manager/`、已安装 `~/.workbuddy/skills/pan115/`、分发包 `dist/pan115.zip`（工作区与仓库各一份，布局为 `pan115/` 前缀）；改动前按快照铁律比对文件数与总字节数。
- **触发条件**：任何需要长期生效的修复或文档增补。
- **影响范围**：三处不一致会导致「已修但运行时仍用旧版」。
- **原因结论**：技能分发链路存在多份副本；而改 `client.py` / `ratelimit.py` / `config.py` / `exceptions.py` / `selftest.py` / `api/` 会牵动既有 20 项自检与全部三处同步。
- **处理结果**：本次两个真实底层缺陷（P-01、P-02）**均在独立执行入口内局部处理，包源码零改动**：靠 `client._limiter = Pacer`、实例级 `oss._url` 覆盖、`NeedPackFallback` 专属异常实现；本次文档更新同步 SKILL.md、本档案、`api-map.md` 一行到三处并重建两个 zip。
- **后续注意事项**：① 若日后把 P-01 / P-02 修进包内，必须同步移除独立入口的对应覆盖并重跑两套自检；② 三处一致性用**逐字节比对**核验，不要只看文件数；③ 分发包新增 references 时保持 `pan115/` 前缀。

## F. WorkBuddy 定时任务首次执行与长跑中断（2026-11-08，automation `adeacba0…`）

> **本组对象（2026-11-08 20:58 用户确认）**：WorkBuddy 应用内定时任务
> `adeacba0-4462-4469-ae79-82e9822d6439`「115 网盘增量快照备份（8 小时）」的
> **2026-11-08 18:25 首次自动化执行会话**（此前无 `memory.md`），及其 20:35 补充诊断与后续轮次。
> **非本次对象**：2026-11-07 的 FreeFileSync → CloudDrive2 → 115 链路（用户明确排除）；
> 其记录仍在 `backup/backup-run.log`、`backup/README-备份说明.md` 与 `HANDOFF.md` 18:20 章节，本组不展开。
>
> **证据文件**：`snapshot-backup/.workbuddy/memory/automations/adeacba0-4462-4469-ae79-82e9822d6439/memory.md`
> （首次会话记忆 + 20:35 追加诊断）、`snapshot-backup/.workbuddy/memory/2026-11-08.md`（20:54 配置变更）、
> `snapshot-backup/state/{run.lock, last_run.json, runs.jsonl, details/*.jsonl}`、
> `snapshot-backup/backup_config.json`、`automation_update view`（prompt / cwds / rrule）、
> `HANDOFF.md` 18:20 章节与 19:10「当前状态总览」。
>
> **时点线**：18:25 触发 → 18:26 轮（`8c87d768b87d`）→ 18:37 轮（`3b4b12fd6d0d`，pid 23252）
> → 19:41 会话内观察 → 19:42 会话结束 → 19:43:06 日志停止 → 20:35 补充诊断
> → 20:40 轮（`5b9d1f6b7200`）→ 20:53 轮（`a4ada159d4e1`）。
> **只依据已有记录整理，不作推断；记录未写明处标「待确认」；会话记忆中的「推断」按原表述保留。**

### P-30 首次自动化执行：前台 10 分钟超时转后台，会话内无法收尾

- **问题现象**：18:25 触发（首次自动化执行，此前无 `memory.md`）。按 prompt 的固定绝对路径执行单条命令 `snapshot_backup.py --config backup_config.json`，未改任何参数/配置；前台 10 分钟超时后自动转后台（task_id `HbW3gZ`），进程未被中断；按纪律持续等待，未调用 TaskStop、未 kill。截至 19:41 本轮仍在运行，`last_run.json` 仍是 18:18:26 的历史值，会话只能汇报「运行中 / 本轮摘要尚未生成」。
- **触发条件**：首次全量约 **3.5 万文件 / 13.5 GiB**（Desktop ~14,580 文件 / 8.2 GiB，xwechat_files ~20,504 文件 / 5.2 GiB），`api_min_interval_ms=1100`（约 0.9 QPS），逐文件至少一次 `/open/upload/init`，耗时超过定时任务会话窗口。
- **影响范围**：会话内拿不到本轮 `result` / `exit_code` / `totals`；已提交状态的源仅工作区（18:37:21）与 Videos（18:37:23），Documents / Desktop 在上传，xwechat_files 未开始。
- **原因结论**：长跑任务与「定时任务会话是有界窗口」不匹配。prompt 硬性纪律 6 已写明「首轮可能持续数小时、不要中断进程、单实例锁跳过重叠触发属正常」，但未解决会话窗口边界；**平台具体回收机制待确认**。
- **处理结果**：未臆造数值，贴出 `runs.jsonl` 尾部并标注归属；未创建任何计划任务/注册表/自启项、未修改 `backup_config.json`、未提高 QPS/并发、未删除云端文件、未做重授权或扫码。**验证结果**：19:41 会话内观察 `details/3b4b12fd6d0d.jsonl` 累计约 1,410 条（uploaded 927 / pack_fallback 475 / failed 8）；`run.lock` 记 `run_id=3b4b12fd6d0d`、`pid=23252`、`started_at=18:37:00`、`snapshot_id=20261108-183700-d0c878`，仅一个 python 进程，单实例锁正常。
- **后续注意事项 / 规避措施**：① 会话内未结束只报「运行中」，不编数值（同 P-27 摘要纪律）；② 不调用 TaskStop / kill；③ 下次执行先读 `run.lock` 与 `last_run.json` 的 mtime 判断上一实例是否仍存活（P-38）。

### P-31 首次执行进程被外部强制终止，轮次摘要与增量状态均未落盘

- **问题现象**：20:35 补充诊断记：明细日志最后写入 **19:43:06**（1,445 条：工作区 5 / Documents 159 / Desktop 1,281；uploaded 955 / pack_fallback 481 / failed 9），随后无写入；pid 23252 不存在，后台 task `HbW3gZ` 已消失；`runs.jsonl` 与 `last_run.json` 仍停在 18:18:26 的 `7aeed68e32f4`（result=ok / exit_code=0）；`run.lock` 残留。
- **触发条件**：时间点紧接上一轮会话结束（19:42）。
- **影响范围**：本轮无摘要、无退出码；Documents / Desktop 未写 state 文件（下轮重扫重传，含已成功上传部分），xwechat_files 未开始，仅工作区、Videos 已提交；`staging/Documents/20261108-182628-f85616/` 残留 98 文件 / 7,609,093 B（HANDOFF 19:10 总览）。
- **原因结论**：判定为**强制终止而非脚本退出** —— 主流程无论正常或 `except Exception` 都会写 `runs.jsonl` + `last_run.json`，两者未更新且 `run.lock` 残留说明 `finally: lock.release()` 未执行；会话记忆原文「推断为会话结束时后台任务被回收」，**具体回收主体待确认**。
- **处理结果**：20:35 本轮仅只读诊断，未重跑、未改配置、未删云端文件。**验证结果**：20:58 复核 `runs.jsonl` 仍只有 18:07–18:18 的 4 行 Videos 小样本测试轮，`last_run.json` 仍为 18:18:26；`run.lock` 已被 20:53 轮（pid 28512 / run_id `a4ada159d4e1`）接管。
- **后续注意事项 / 规避措施**：① 用「摘要与锁是否更新」区分脚本正常退出与外部终止；② 残留锁不阻断下轮（`RunLock.acquire()` 用 `_pid_alive(pid)` 判定，pid 已死自动 unlink 并重新加锁）；③ 不要把 18:18 历史轮 `exit_code=0` 当作首次自动化执行结果汇报。

### P-32 结构性风险：跨调度周期长跑不成立，首轮反复中断重试

- **问题现象**：会话记忆「结构性风险」原文：若每轮会话结束都回收后台进程，则「跨调度周期长跑」不成立，首轮全量会反复中断重试。后续 `details/5b9d1f6b7200.jsonl`（20:40，162 行）与 `details/a4ada159d4e1.jsonl`（20:53，117 行）中，Documents 源再次出现相同 `pack_fallback` 与 `SignatureDoesNotMatch` 样本。
- **触发条件**：设计假设「单实例锁 + `lock_stale_after_s=108000`（30 h）可跨 1–2 个 8 小时调度周期」（P-08），叠加会话级后台进程回收。
- **影响范围**：每轮从已提交状态之后重扫重传，首轮始终无法收敛；`runs.jsonl` 至今无 18:18 之后的新摘要行。
- **原因结论**：「进程能跨调度周期存活」的假设与定时任务会话生命周期不匹配；**平台是否提供跨会话存活的托管方式待确认**。
- **处理结果**：会话记忆给出可行解：在用户手动保持存活的终端里跑完整轮（调度触发会被锁跳过，`exit_code=2` 属正常），或使用跨会话存活的托管方式；明确不得用计划任务/自启项（纪律 4）、不得提 QPS。**验证结果**：20:58 复核 `run.lock` 为 20:53 轮 pid 28512，`details/a4ada159d4e1.jsonl` 末次写入时间接近复核时刻，说明该轮当时仍活跃；是否跑完**待确认**。
- **后续注意事项 / 规避措施**：① 首轮全量安排在能持续存活的终端里跑完；② 不用提高 QPS / 并发压缩时长；③ 调度触发被锁跳过（`exit_code=2`）是预期，不重跑、不加锁干预。

### P-33 打包兜底未生效的会话内观察（勿与打包链路故障混淆）

- **问题现象**：会话记忆 19:41 记「打包未生效（members=0），逐文件回退导致耗时显著拉长」；`details/3b4b12fd6d0d.jsonl` 有 `pack_fallback` 481 条但**无任何 `kind=pack` 的 uploaded 记录**；而更早的 18:26 轮 `details/8c87d768b87d.jsonl` 有 **2 条 pack 上传成功**（members=32 / 98，size 174080 / 7720960 B）。
- **触发条件**：大量文件命中 `init status=8 code=702 缺二次校验参数` 走兜底通道（P-01）；18:37 轮最后一条为 `Desktop/.../线性代数考试宝典_文字版.pdf` 的 `pack_fallback`，该源仍在上传时进程被终止。
- **影响范围**：兜底文件未成包上传，请求数与耗时按逐文件线性增长；未完成源的兜底副本留在 staging。
- **原因结论**：**待确认**。记录只给出会话内观察「members=0」；从日志看也可能是「打包阶段尚未执行即被终止」，记录未明确，**不推断为打包逻辑缺陷**。
- **处理结果**：无修复记录（**待确认**）；20:35 诊断仅只读。**验证结果**：18:26 轮 pack 成功 2 个，证明打包链路本身可用；18:37 / 20:40 / 20:53 三轮均无 `kind=pack` 记录。
- **后续注意事项 / 规避措施**：① 判断兜底是否生效看 `kind=pack` 的 uploaded 与 `members`，不要只看 `pack_fallback` 条数；② 进程被终止时优先核对 staging 残留与包清单；③ 恢复按包内清单还原（P-01）。

### P-34 首次执行暴露的上传错误：OSS `SignatureDoesNotMatch` / `CallbackFailed`

- **问题现象**：会话记忆明细失败样本为 `OSS InitiateMultipartUpload [SignatureDoesNotMatch]`（7 条，多为大文件分片）与 `OSS PutObject [CallbackFailed]`（1 条）；日志统计 18:37 轮 failed 9 = `SignatureDoesNotMatch` 8 + `CallbackFailed` 1，样本含 `Documents/MailMasterData/local_events.db`、`tq4meishijia@gmail.com_3360/content.db`。后续 20:40 / 20:53 轮同样出现 `SignatureDoesNotMatch`（各 2 条）。
- **触发条件**：大文件分片上传与 OSS 回调阶段。
- **影响范围**：单文件失败 → 该源 `failures` 非空 → 状态不提交（P-09）。
- **原因结论**：**待确认**（记录未给出签名或回调失败的根因分析）。不得归因为 P-02 的三级域名问题：那条已修复且现象不同。
- **处理结果**：无修复记录（**待确认**）；按失败隔离继续其他文件；会话记忆注明「最终 errors 以本轮结束后 `last_run.json` 为准」，但该摘要未生成。**验证结果**：18:37 轮 9 条失败、20:40 轮 2 条、20:53 轮 2 条（复核时该轮仍活跃）；是否为同一批文件**待确认**。
- **后续注意事项 / 规避措施**：① 失败样本要记全 API 名与错误码，区分签名、回调、域名三类；② 真实账号不制造频控（P-28）；③ 该源未提交状态下轮重传属安全方向，不要手工「跳过」。

### P-35 配置变更与运行中轮次重叠：旧配置轮次的判据

- **问题现象**：`snapshot-backup/.workbuddy/memory/2026-11-08.md`（20:54）记：用户停用备份源 `2026-11-07-17-22-57`（`enabled: true -> false`，保留配置项与 path 便于回滚），automation prompt 源描述由 5 个改为 4 个启用源，并加入「摘要源列表不一致时先看 `started_at` 是否早于 2026-11-08 20:54」的判据；20:53:25 启动的 run_id `a4ada159d4e1` / snapshot `20261108-205325-9ea9a1`（pid 28512）早于配置落盘（20:54:03），进程内存仍是旧 5 源配置，本轮仍备份了该工作区且状态已提交。
- **触发条件**：配置变更与正在运行的轮次时间重叠。
- **影响范围**：不判时点会把旧配置轮次误报为「配置被改 / 未生效」；云端只增不删，本轮已上传内容无法由脚本自动撤销。
- **原因结论**：`snapshot_backup.py:834` 的 `execute()` 按 `sources[].enabled` 过滤、`load_config()` 默认 enabled=true；`--only` 只支持单源、无法用于排除，故选 enabled 开关；进程启动时载入配置，运行中改动自下一轮生效。
- **处理结果**：按脚本纪律未中断进程；改动自下一轮生效；未删除任何本地状态文件与云端历史快照。**验证结果**：JSON 解析正常（启用 4 / 停用 1）；`--status` 只读加载成功；20:58 复核 `backup_config.json` 工作区源 `enabled=false`，其余 4 源 `enabled=true`。
- **后续注意事项 / 规避措施**：① 对比摘要前先核对 `started_at` 与配置变更时间；② 不因配置变更中断运行中进程；③ 云端只增不删，已上传内容不可自动撤销。

### P-36 首次执行会话的纪律遵守与「不臆造数值」

- **问题现象 / 约束**：首次会话记录明确列出「未创建任何计划任务/注册表/自启项，未修改 `backup_config.json`，未提高 QPS/并发，未删除云端文件，未做重授权或扫码」；因 `last_run.json` 仍为 18:18 历史值，汇报为「运行中 / 本轮摘要尚未生成」，未臆造 result、exit_code、totals，并贴出 `runs.jsonl` 尾部标注归属。
- **触发条件**：长跑未结束、本轮摘要不可用。
- **影响范围**：若直接按 `last_run.json` 汇报，会把 18:18 的测试轮 `exit_code=0` 误报成首次自动化执行结果。
- **原因结论**：摘要文件是「上一轮已完成」的快照，不是当前运行态（与 P-38 同源）。
- **处理结果**：按 automation prompt 纪律 5 与 P-27「摘要不可解析时贴日志尾部」执行。**验证结果**：20:58 复核 `last_run.json` 仍为 `7aeed68e32f4` / `result=ok` / `exit_code=0` / `started_at=18:18:21`；`runs.jsonl` 4 行全为 18:07–18:18 的 Videos 小样本测试轮。
- **后续注意事项 / 规避措施**：① 汇报前比对 `last_run.json` 的 run_id / started_at 与 `run.lock` 当前 run_id；② 不一致时只报运行中与已观察到的明细计数；③ 禁止自动重授权 / 扫码（P-12）、禁止改配置提 QPS。

### P-37 automation prompt 自包含设计与退出码动作

- **问题现象 / 约束**：`automation_update view`（20:58 复核）：id `adeacba0-4462-4469-ae79-82e9822d6439`、`ACTIVE`、`FREQ=HOURLY;INTERVAL=8`、`cwds=C:/Users/Administrator/agents/workbuddy/2026-11-07-17-22-57/snapshot-backup`；prompt 含 4 个固定绝对路径（脚本 / 配置 / state / last_run.json）、单条 Bash 命令、4 个启用源说明、汇报字段清单、`started_at < 20:54` 判据、6 条硬性纪律（退出码 0/1/2/3/4 语义、禁自动重授权、禁立即重跑、禁 OS 计划任务 / 改配置 / 提 QPS / 删云端、摘要不可解析贴日志尾部、首轮可能数小时不要中断）。
- **触发条件**：定时任务每次是全新会话、无内存状态（P-11）。
- **影响范围**：prompt 是否自包含直接决定会话能否正确执行与汇报。
- **原因结论**：平台侧调度不携带上下文；绝对路径与退出码动作必须写进 prompt。
- **处理结果**：prompt 于 20:54 更新（源描述 5→4、加入时点判据），调度频率、ACTIVE 状态、cwds 均未改。**验证结果**：`automation_update list` 与 `view` 均显示 ACTIVE / 8 小时；`backup_config.json` 与 prompt 的启用源一致（4 个）。
- **后续注意事项 / 规避措施**：① 改源清单只改 `backup_config.json`，并同步 prompt 描述与判据；② 不在 prompt 之外假设路径；③ 定时任务会话只做「唤起 + 读摘要 + 汇报」，LLM 不参与逐文件判断（P-27）。

### P-38 首次执行后的状态判据：锁 / 明细 / 摘要三者分工

- **问题现象**：20:58 复核：`run.lock` 为 pid 28512 / run_id `a4ada159d4e1` / started_at 20:53:25；`last_run.json` 仍 18:18:26；`runs.jsonl` 仍 4 行；`details/a4ada159d4e1.jsonl` 有 117 行（uploaded 2 / pack_fallback 113 / failed 2）且末次写入时间接近复核时刻。
- **触发条件**：长跑进程仍在运行，本轮摘要未生成。
- **影响范围**：只看摘要会误判「没有执行」或「执行成功」。
- **原因结论**：三类文件职责不同 —— `run.lock` 是运行态、`details/*.jsonl` 是逐文件进度、`runs.jsonl` / `last_run.json` 是已完成轮次摘要。
- **处理结果**：会话记忆「下次执行注意」1–4 已固化：先读 `run.lock` 与 `last_run.json` 的 mtime；存活实例触发会 `exit_code=2` 跳过，不重跑不加锁干预；摘要更新到新 run_id 才完整汇报；`exit_code=3` 提示人工 `auth quicklogin`、4 说明安全中止；摘要不可解析贴 `runs.jsonl` 尾部。**验证结果**：上述三者状态复核一致；pid 28512 是否仍存活**待确认**（`run.lock` 存在不等于 pid 存活，需 `_pid_alive` 判定）。
- **后续注意事项 / 规避措施**：① 判运行中用 `run.lock` 的 pid 存活 + `details` 末条时间，不用摘要；② 残留锁由 `RunLock.acquire()` 的 `_pid_alive` 自动清理；③ 清理 staging 残留先列清单、确认无活跃进程占用、小批量（HANDOFF 待办 2）。

## G. 2026-12-29 两次真实备份暴露的缺陷与包源码修复（追加组）

> 来源：① `Desktop/workspace` 打包上传任务（15:41 日志，`workspace-备份-20261229.zip` 41,375,616 B）；
> ② `Desktop/myshit/无机化学` 打包上传任务（15:42 日志，`无机化学-备份-20261229.zip` 312,222,346 B）。
> 两次任务均由 Agent 现场绕过（手工放大 `--part-size` 或改包内 `oss.py`），本节把根因、包源码修复与验证闭环固化。
> 独立快照入口 `C:/Users/Administrator/agents/workbuddy/2026-11-07-17-22-57/snapshot-backup` 目录经核查已不在本机，
> P-02/P-29/P-34 中「实例级覆盖、不改包源码」属当时历史决策；自本次起相关修复直接落在包源码内。

### P-39 OSS 分片上传 CompleteMultipartUpload 回调必报 `code=10002` 校验文件失败

- **问题现象**：默认 20 MiB `upload_part_size` 下，凡未命中秒传且体积 >20 MiB 的文件，分片传至 100% 后回调报 `{"state": false, "message": "校验文件失败，请重新上传。", "code": 10002}`，云端目录查无此文件（入库失败）。两次备份（39.5 MiB 与 297.8 MiB zip）均复现。
- **触发条件**：`UploadAPI.upload_file`、`resume_upload` 或 `backup Uploader.transmit` 在 `file_size > part_size` 时调用 `OssUploader.multipart_upload`，向 OSS `CompleteMultipartUpload` 携带 init 返回的 `callback`/`callback_var`。
- **影响范围**：手动 `upload` 大文件与 `backup run` 中 >20 MiB 的非秒传文件；失败后 OSS bucket 残留未登记对象，且浪费时间与上行带宽。
- **原因结论**：真实探测 `POST /open/upload/init` 得到 `callbackBody` 为 `bucket=${bucket}&object=${object}&size=${size}&sha1=${sha1}&pick_code=${x:pick_code}...`。`PutObject` 响应头含 `x-oss-hash-sha1`（实测确认），OSS 回调 `${sha1}` 取自该哈希；而 `CompleteMultipartUpload` 响应头只有 `x-oss-hash-crc64ecma` 与分片组合 ETag，**不产整文件 SHA1**。三组对照实验（回调改 `${x:sha1}` 自定义变量、`callbackBody` 直接写死本地 SHA1 字面量、InitiateMultipartUpload 写入 `x-oss-meta-sha1` 元数据）全部仍返回 `code=10002`，证明 115 服务端校验的是 OSS 侧对象哈希而非客户端传入字段，分片合并对象在这条入库链路下不可修复。
- **处理结果**：① `OssUploader.put_object` 支持传入二进制文件流并设置 `Content-Length`（STS 过期重试前自动 `seek(0)`），不再把整文件 `read()` 进内存；② `upload_file`、`resume_upload` 与 `backup/uploader.py transmit` 统一改为流式 PutObject（>5 GiB 明确报 `UploadError` 边界）；③ `--part-size` / `part_size` 仅保留兼容签名，显式传小于文件大小值时发 `UserWarning` 并忽略；④ 顺带修复回调解析：115 成功回调的 `file_id`/`pick_code` 嵌在 `data` 内，导致 CLI 输出 `None` 且 `backup` 记录 `fid=""`，现于 `_parse_callback_result` 提升至顶层（原 `data` 保留）。**验证结果**：离线自检 24/24（含流式断言与嵌套 data 提升用例）；2026-12-29 真机两次默认/小 part-size 上传云端 size 与 SHA1 逐位一致：`.pan115_verify_default.bin`（file_id `3594657155476621280`，98,305 B）与 `.pan115_verify_smallpart.bin`（file_id `3594657304810620860`，65,543 B）。测试文件留在 115 根目录，未擅自 `rm`，用户可自行清理。
- **后续注意事项 / 规避措施**：① 不要再用 `--part-size` 硬凑单请求，直接 `upload 文件 -t 目标目录` 即可；② `OssUploader.multipart_upload` 仅保留作不带 115 回调的底层 OSS 测试用途；③ PutObject 为单请求整传，不支持字节级断点续传，失败重试整文件重传（未变内容可能秒传）。

### P-40 OSS `SignatureDoesNotMatch`（历史 E-0005，16 次复现）与三级域名修复固化进包源码

- **问题现象**：2026-11-08 起分片/直传多次报 `SignatureDoesNotMatch`（历史台账 E-0005 记录 16 次、状态「待确认」）；11-08 晚另有 `SecondLevelDomainForbidden`。11-08 的方案是在独立入口用 `types.MethodType` 覆盖 `oss._url`，包内源码未改，导致后续新会话在包内 `OssUploader` 上再次踩雷。
- **触发条件**：直接调用包内 `scripts/pan115/oss.py`（不经独立入口补丁）进行 OSS PutObject / InitiateMultipartUpload / CompleteMultipartUpload。
- **影响范围**：包内 `upload` 与 `backup` 的所有真实直传链路。
- **原因结论**：三处缺陷：① `_url` 拼二级域名（应三级 `{bucket}.{endpoint}`，对应 P-02）；② `oss_signature` 的 `CanonicalizedResource` 对 `sub_resources={"uploads": ""}` 拼成裸 `?`（应为 `?uploads`，空值子资源须保留 key），与实际请求 URL 不符触发 `SignatureDoesNotMatch`；③ `_complete_multipart` 实际发送 `Content-Type: application/xml` 但未把该值传给签名，导致签名 Content-Type 行为空串。
- **处理结果**：①②③ 前两点与第三点已在 2026-12-29 无机化学备份任务中修入包内 `oss.py`（`_url` 三级域名、空子资源输出 `k`、`complete` 传 `content_type="application/xml"`），本次补齐自检与经验库固化：`K-02` 改为「包源码已修复」，`K-03` 由「待确认」改为「已确认 / solution_verified=True」，范围扩至 `ALL_IMPL`。历史台账 `ledger.jsonl` / `backup-experience.jsonl` 中 E-0003/E-0005 按只追加纪律不改写。**验证结果**：`test_oss_url_and_canonical_vector` 用独立 HMAC-SHA1 复算 `POST\n\napplication/xml\n{date}\nx-oss-security-token:tok\n/bkt/obj?uploads` 与 `partNumber=2&uploadId=u=1` 排序断言全过；`selftest` 24/24 通过。注：P-34 当时汇总了多种 OSS 失败（含 `CallbackFailed` 连接失败），其历史条目本身保持原记录，`SignatureDoesNotMatch` 部分根因以本条 P-40 为准。
- **后续注意事项 / 规避措施**：① 独立快照目录已不在本机，不要再照旧文档手写 `MethodType` 覆盖 `oss._url`；② `references/backup-experience.md` / `.jsonl` 是历史台账镜像，历史条目字段不因 PATTERNS 更新而回写，后续新复现会按新 K-03 结论记录。

### P-41 Git Bash 下 `ls /` 报 `code=430004` 与 Python 解释器混淆

- **问题现象**：`workspace` 备份任务日志记录 `pan115 ls /` 报 `430004`，而不带参数 `ls` 正常；同一任务还出现运行环境缺 `requests`（需现场 `python -m pip install requests`）。
- **触发条件**：在 Git Bash / MSYS 终端执行 `python -m pan115 ls /`（或 `mkdir -p /`、`upload -t /` 等把 `/` 作为独立参数传入的命令）。
- **影响范围**：所有在 Git Bash 下按文档字面复制 `ls /` 或 `-p /` 的用户与 Agent。
- **原因结论**：MSYS2 的 POSIX→Windows 参数转换会把独立参数 `/` 改写成 Git 安装根目录（本机实测改写为 `C:/Users/Administrator/AppData/Local/Programs/WorkBuddy/versions/5.13.2/resources/vendor/PortableGit/`）。CLI 收到该 Windows 路径后当作云端路径逐级解析，115 返回 `code=430004 文件（夹）不存在或已删除`。`ls` 不带参数时默认 `"0"`，故不受影响。依赖问题则因本机 `python` 指向 WorkBuddy 自带 Python 3.13，而 Agent 脚本常用 `C:/Python314/python.exe`（3.14），两个解释器各自隔离 site-packages。
- **处理结果**：`FsAPI.resolve_path` 在路径解析前检测「盘符开头 + 目录名为 PortableGit/Git + 本地存在 `bin/bash.exe` 或 `git-bash.exe`」的 Git 安装根并还原为 `"0"`，非 Git 目录不误伤；SKILL.md 速查表与 `api-map.md` 补充 Git Bash 下推荐 `ls` / `ls 0` / `ls //`；环境章节注明两个解释器路径与各自 `python -m pip` 规则（两者现已均装 `requests 2.34.2`）。**验证结果**：Git Bash 原样执行 `python -m pan115 ls /` 已从报 430004 变为正常列出根目录（云下载、手机相册、影视库、公共、共享目录、资源、备份等）；离线 `test_resolve_msys_git_root` 正反向断言通过。
- **后续注意事项 / 规避措施**：① 在 Git Bash 脚本里写根目录优先用 `0` 或 `//`，最稳妥；② 跑 `python -m pan115` 用哪个 `python` 就用哪个 `-m pip`，跨解释器混跑前先 `-c "import requests"`。

## 附：最小复现 / 核验命令

```bash
# 离线自检（不触网、不需要凭据）
cd <本技能目录>/scripts && python -m pan115 backup selftest
cd <本技能目录>/scripts && python -m pan115 selftest
python "<工作区>/snapshot-backup/snapshot_backup.py" --selftest          # 28/28

# 只读核验（不上传）
python "<工作区>/snapshot-backup/snapshot_backup.py" --config "<工作区>/snapshot-backup/backup_config.json" --dry-run --only Videos
python "<工作区>/snapshot-backup/snapshot_backup.py" --config "<工作区>/snapshot-backup/backup_config.json" --status

# 真实账号最小样本（低峰、只跑小源）
python "<工作区>/snapshot-backup/snapshot_backup.py" --config "<工作区>/snapshot-backup/backup_config.json" --only Videos
```
