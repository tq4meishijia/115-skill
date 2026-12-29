"""115 自动备份「执行经验」沉淀引擎（增量累积、只追加、不覆盖历史）。

需求映射：

* **结构化** —— 每条经验固定字段：失败项 / 错误信息 / 原因判断 / 已验证的解决方案 /
  适用范围 / 验证状态 / 追溯信息 / 复用动作；台账为 JSONL，一行一条，机器可读。
* **可复用** —— ``PATTERNS`` 与 ``references/backup-troubleshooting.md`` 的稳定编号
  ``P-xx`` 对齐；``brief()`` 直接给出下一轮应执行的动作，避免重复试错。
* **可追溯** —— 每条含 ``run_id``、发生/沉淀时间、来源实现、原始错误、证据文件路径、
  失败项样例；每次复现另写一条 occurrence，累计次数由聚合得出。
* **增量累积且不覆盖历史** —— ``ledger.jsonl`` / ``occurrences.jsonl`` / 技能内镜像
  **只追加、从不改写、从不截断**；经验条目写入后不可变（无计数字段），
  出现次数由 occurrence 聚合计算。打包/同步若把技能内镜像换成旧版本，
  下一轮 ``sync_skill_files()`` 按 ``id`` 补齐缺失行，历史不丢。
* **保持兼容** —— 纯标准库、无相对导入（可被独立入口以文件方式加载）、不产生网络
  请求、不触碰上传/状态/限速/退出码；调用方一律 try/except 包裹，失败仅告警。

目录布局：:

    规范化台账（运行时状态，不参与打包）
        ~/.pan115/backup/experience/ledger.jsonl
        ~/.pan115/backup/experience/occurrences.jsonl
    技能内沉淀（供后续自动备份执行参考）
        <skill_root>/references/backup-experience.jsonl   （只追加镜像）
        <skill_root>/references/backup-experience.md      （台账的确定性派生视图）

可用环境变量覆盖：``PAN115_EXPERIENCE_DIR``、``PAN115_SKILL_ROOT``（离线自检用）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SCHEMA_ENTRY = "pan115.backup.experience/v1"
SCHEMA_OCCURRENCE = "pan115.backup.experience.occurrence/v1"
LEDGER_NAME = "ledger.jsonl"
OCCURRENCES_NAME = "occurrences.jsonl"
SKILL_MIRROR_NAME = "backup-experience.jsonl"
SKILL_VIEW_NAME = "backup-experience.md"
CLEAN_FINGERPRINT = "__clean__"       # 无失败项的轮次也要留痕，保证可追溯与幂等
MAX_GROUPS_PER_RUN = 200              # 单轮最多新增经验组，防异常日志撑爆台账
MAX_SAMPLE_ITEMS = 5                  # 每条经验保留的失败项样例数

__all__ = [
    "SCHEMA_ENTRY", "SCHEMA_OCCURRENCE", "paths", "default_store_dir",
    "resolve_skill_root", "normalize_error", "fingerprint", "extract_failures",
    "distill_records", "distill_from_snapshot_state", "distill_from_backup_state",
    "preflight", "sync_skill_files", "render_view", "brief", "format_brief_text",
    "verify", "load_entries", "load_occurrences",
]


# ----------------------------------------------------------------------
# 路径与时间
# ----------------------------------------------------------------------
def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def default_store_dir() -> Path:
    """规范化台账目录：两条自动备份链路共用，保证经验跨实现可复用。"""
    env = os.environ.get("PAN115_EXPERIENCE_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".pan115" / "backup" / "experience"


def resolve_skill_root(explicit: Optional[str | Path] = None) -> Path:
    """定位技能根（含 SKILL.md + references/），兼容仓库源与已安装 skill 两种布局。"""
    if explicit:
        return Path(explicit)
    env = os.environ.get("PAN115_SKILL_ROOT")
    if env:
        return Path(env).expanduser()
    here = Path(__file__).resolve()
    for base in (here.parent, *here.parents):
        if (base / "SKILL.md").is_file() and (base / "references").is_dir():
            return base
    return Path.home() / ".workbuddy" / "skills" / "pan115"


def paths(store_dir: Optional[str | Path] = None,
          skill_root: Optional[str | Path] = None) -> Dict[str, Path]:
    sd = Path(store_dir).expanduser() if store_dir else default_store_dir()
    sr = resolve_skill_root(skill_root)
    return {
        "store": sd,
        "ledger": sd / LEDGER_NAME,
        "occurrences": sd / OCCURRENCES_NAME,
        "skill_root": sr,
        "mirror": sr / "references" / SKILL_MIRROR_NAME,
        "view": sr / "references" / SKILL_VIEW_NAME,
    }


# ----------------------------------------------------------------------
# 只追加 JSONL 读写
# ----------------------------------------------------------------------
def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    """读取 JSONL；畸形行跳过但不拒绝整个台账（末行撕裂按 P-10 自动丢弃）。"""
    rows: List[Dict[str, Any]] = []
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return rows
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _nonempty_lines(path: Path) -> int:
    try:
        return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    except (OSError, UnicodeError):
        return 0


def _append_rows(path: Path, rows: Sequence[Dict[str, Any]]) -> int:
    """唯一允许的写操作：追加。绝不 truncate / rewrite / replace 既有行。"""
    if not rows:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(payload)
    return len(rows)


def _atomic_write(path: Path, text: str) -> None:
    """派生视图专用：原子替换。视图由只追加台账确定性生成，替换不损失历史。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _next_seq(rows: Iterable[Dict[str, Any]], prefix: str) -> int:
    best = 0
    for r in rows:
        rid = str(r.get("id", ""))
        if rid.startswith(prefix + "-") and rid[len(prefix) + 1:].isdigit():
            best = max(best, int(rid[len(prefix) + 1:]))
    return best + 1


def load_entries(p: Optional[Dict[str, Path]] = None) -> List[Dict[str, Any]]:
    p = p or paths()
    return [r for r in _read_jsonl(p["ledger"]) if r.get("schema") == SCHEMA_ENTRY]


def load_occurrences(p: Optional[Dict[str, Path]] = None) -> List[Dict[str, Any]]:
    p = p or paths()
    return [r for r in _read_jsonl(p["occurrences"]) if r.get("schema") == SCHEMA_OCCURRENCE]


# ----------------------------------------------------------------------
# 已验证解决方案目录（与 references/backup-troubleshooting.md 的 P-xx 对齐）
# ----------------------------------------------------------------------
def _p(key, rx, category, title, cause, cause_status, solution, verified,
       verification, implementations, conditions, not_applicable, refs, action,
       *, applicable=True):
    return {
        "key": key,
        "rx": re.compile(rx, re.I),
        "category": category,
        "title": title,
        "cause": cause,
        "cause_status": cause_status,
        "solution": solution,
        "solution_verified": verified,
        "verification": verification,
        "scope": {
            "implementations": implementations,
            "conditions": conditions,
            "not_applicable": not_applicable,
        },
        "refs": refs,
        "action": action,
        "applicable": applicable,
    }


ALL_IMPL = ["pan115-backup", "snapshot-backup"]

PATTERNS: List[Dict[str, Any]] = [
    _p("K-01", r"status\s*[=:]\s*8|code\s*[=:]\s*702|sign_check|二次校验缺少|拒绝直传|NeedPackFallback",
       "上传", "upload/init 返回 status=8/code=702，服务端拒绝直传",
       "秒传库命中的极常见小文件（如 desktop.ini）被服务端拒绝直传，返回的二次校验参数 bucket/object/sign_key/sign_check 全空；不是秒传成功，也不是普通失败。",
       "已确认",
       "抛 NeedPackFallback，把文件复制到项目 staging（保持相对层级）后打 tar（成员名=原相对路径），上传至 __打包文件__/pack-*.tar；单包上限 pack_max_bytes=256 MiB，超上限分卷。",
       True,
       "2026-11-08 18:07 轮 run_id=56204d33f1aa 三个文件全部报此错且状态未提交；改为打包兜底后 18:14 轮 run_id=2f0d99cacbd4 上传成功（runs.jsonl 实证）。",
       ALL_IMPL, "upload/init 返回 8/702 且凭证字段为空时",
       "status=1/2 的正常直传或随机内容探针文件；不得把所有秒传命中都当成拒绝", ["P-01", "P-04"],
       "直接走打包兜底，不要重试 init、不要当秒传成功、不要判定为源级失败。"),
    _p("K-02", r"SecondLevelDomainForbidden|third level domain|二级域名",
       "OSS", "OSS 报 SecondLevelDomainForbidden",
       "既有 oss.py 用二级域名拼 URL，OSS 侧拒绝；canonical resource 仍是 /{bucket}/{object}。",
       "已确认",
       "URL 必须为 https://{bucket}.{endpoint}/{object}（三级域名），签名 canonical resource 不变。包源码 oss.py _url 已固化该修复（2026-12-29），无需再对实例打 MethodType 补丁。",
       True,
       "2026-11-08 18:07 轮 sync.ffs_lock 报此错，改三级域名后成功；2026-12-29 已固化进包源码 oss.py._url 并由 selftest 向量断言。",
       ALL_IMPL, "任何 OSS PutObject / InitiateMultipartUpload 报该错误码时",
       "非 OSS 域名类错误；签名串本身不要改", ["P-02", "P-29"],
       "核对 URL 主机是否为 {bucket}.{endpoint}，只改主机拼法，不动签名算法。"),
    _p("K-03", r"SignatureDoesNotMatch|signature we calculated|签名.*不匹配",
       "OSS", "OSS 分片上传初始化 SignatureDoesNotMatch",
       "旧 oss.py 两处签名串与服务端不一致：① oss_signature 对空值子资源(如 uploads:'')输出 '?' 后丢弃参数名，而请求 URL 为 ?uploads，canonical resource 不匹配；② _complete_multipart 发 Content-Type: application/xml 却按空 Content-Type 签名。",
       "已确认",
       "包源码 oss.py 已修复：空值子资源输出参数名 k（?uploads），_complete_multipart 显式 content_type='application/xml' 入签，_url 改三级域名；升级包源码即可，勿改 AK/SK 或盲重试。",
       True,
       "2026-12-29 无机化学备份轮次定位并在真实账号修复（oss.py）；同日 selftest 增加独立 HMAC 向量断言（含 ?uploads 与 application/xml 入签）通过。",
       ALL_IMPL, "OSS InitiateMultipartUpload / CompleteMultipartUpload 签名校验阶段",
       "115 网关 /open/ 接口的业务码错误；也不得把本问题误当 STS 密钥错误", ["P-02", "P-40"],
       "核对包内 oss.py 是否已含空子资源与 Content-Type 修复；若仍报则打印 StringToSign 逐项比对。"),
    _p("K-04", r"770004|\b406\b|\b429\b|频控|throttl|rate.?limit|Too Many Requests|tripped|熔断",
       "限速", "业务码 770004/406 或 HTTP 429 触发频控",
       "真实限流以业务码 770004/406 为主而非 HTTP 429；官方未公开任何 QPS 数值，2 QPS 只是工程假设。",
       "已确认",
       "立即停本轮业务请求：冷却 300 s 起、探测失败翻倍、单发探测 ×5 成功才 RAMP 0.5→1.0（永不 2 QPS）、连续 3 轮失败熔断退出 3；禁止提高并发或速率硬冲。",
       True,
       "离线故障注入：包内 backup selftest 频控/恢复/RAMP 断言；真实账号禁止制造频控（P-28）。",
       ALL_IMPL, "≤1 QPS 红线下的 /open/ 请求被业务码或 429 拒绝时",
       "OSS 直传错误；OSS 不占 1 QPS 预算", ["P-13", "P-14", "P-15", "P-16", "P-28"],
       "按冷却→探测→RAMP 恢复，绝不立即重跑、绝不调高速率。"),
    _p("K-05", r"40199002|AuthError|授权失效|auth_required|凭据已失效|key invalid|尚未授权",
       "授权", "授权失效 / 设备码会话过期",
       "40199002 为设备码会话服务端 TTL（约 2 分钟）过期；运行期 AuthError 为 access_token 失效。",
       "已确认",
       "人工执行 python -m pan115 auth quicklogin 扫码；禁止自动重授权、禁止重试、禁止用 auth openlist 做首次授权。",
       True,
       "2026-11-07/11-08 真机端到端复验（14:22 扫码授权成功）；包内 D7 断言授权失效返回退出码 2 而非熔断 3。",
       ALL_IMPL, "退出码 2（包内）/3（独立入口）或出现 AuthError 时",
       "长轮询 30s 读超时属正常现象，不是授权失效", ["P-12"],
       "明确提示人工扫码，本轮不重试、不改凭据。"),
    _p("K-06", r"lock_conflict|已有存活|SKIPPED|单实例锁|run\.lock",
       "调度", "单实例锁冲突 / 本轮 SKIPPED",
       "首轮全量可能跨越多个 8 h 调度周期，重叠触发被单实例锁跳过属设计内正常行为。",
       "已确认",
       "第二实例直接退出（包内 4 / 独立入口 2），不中断存活进程、不清理他人锁；只有持锁者能 release，stale 阈值 30 h 兜底。",
       True,
       "离线断言 test_lock_transitions；P-18 修复 SKIPPED 误删他人锁后已固化。",
       ALL_IMPL, "run.lock 中 pid 仍存活时",
       "锁文件残留但 pid 已退出（走 stale 接管，不是跳过）", ["P-08", "P-11", "P-18", "P-19"],
       "如实汇报本轮跳过，保持存活实例继续运行。"),
    _p("K-07", r"StateCorrupt|state\.jsonl|畸形行|torn|状态文件损坏",
       "状态", "状态日志畸形 / 状态文件损坏",
       "非末尾畸形行说明日志已损坏，继续读会谎报成功；仅末行撕裂可安全丢弃。",
       "已确认",
       "非末尾畸形行显式报错退出 1；仅末行撕裂自动丢弃并记 warning；状态提交一律 .tmp + os.replace 原子替换。",
       True,
       "离线断言 test_state_torn_and_atomic + test_reporter_schema。",
       ALL_IMPL, "读取 state journal / snapshot 时",
       "空文件或首次运行（按空状态全量重备）", ["P-10"],
       "拒绝谎报成功，保留原日志供人工核查，下轮重扫。"),
    _p("K-08", r"state_committed|resume_pending|部分失败|失败不提交状态|下轮重试|状态未推进|status=failed|status=error|status\s*=\s*partial",
       "状态", "部分失败 / 状态未提交 / resume_pending",
       "源级零失败才原子提交状态；任一文件或扫描失败则整个源状态不变，下轮重扫以避免漏备。",
       "已确认",
       "不要立即重跑、不要手工推进状态；下一调度周期自动重试该源。汇报时逐源列出 state_committed。",
       True,
       "独立入口 --selftest「失败轮状态文件字节不变」+「下轮重新备份上次失败文件」两项实证。",
       ALL_IMPL, "存在 failed 文件、scan_errors 或 fatal 时",
       "dry_run 轮次（本来就不提交状态）", ["P-09"],
       "核对失败项与证据，等下一轮自动重试。"),
    _p("K-09", r"PermissionError|拒绝访问|被占用|WinError\s*(5|32)|locked|ShareViolation",
       "本地IO", "本地文件被占用 / 权限不足 / Windows 锁句柄未关",
       "Windows 下热文件被其他进程独占读取失败；另有一类历史缺陷是写锁后未关 fd 导致 unlink PermissionError。",
       "已确认",
       "文件级：以共享读复制到 staging 后打包上传；锁文件级：写锁即关句柄；两者都不改备份判定逻辑。",
       True,
       "P-19 缺陷修复已固化进离线断言；P-34 记录 7,477 个热文件属预期内警告。",
       ALL_IMPL, "Windows 本地扫描/打包阶段出现占用或权限异常时",
       "云端 API 错误；不要把所有 OSError 都归为占用", ["P-19", "P-34", "P-04"],
       "走共享复制 + 打包兜底；锁相关错误检查句柄是否已关闭。"),
    _p("K-10", r"ObjectNotFoundError|folder_info_by_path|ensure_dir|APIError.*folder|遍历中断",
       "目录", "云端目录查询 / 逐级建目录异常",
       "folder_info_by_path 对不存在目录可能抛 ObjectNotFoundError 或 APIError，单一查询不足以判定目录是否存在。",
       "已确认",
       "ensure_dir 用「路径查询 → mkdir → 目录清单兜底」三层，并在本轮缓存 cid；源嵌套与状态自引用用 exclude_rel_dirs 排除。",
       True,
       "真实账号 Videos 源云端回读确认 4 级目录、Captures/ 与 __打包文件__/ 均在位。",
       ALL_IMPL, "创建或解析 /自动备份/{设备}/{源}/{快照}/ 各级目录时",
       "目录确实存在且清单可读的正常路径", ["P-05", "P-06", "P-07"],
       "按三层兜底建目录，不要因单次查询异常判源失败。"),
    _p("K-11", r"stat 失败|scan_error|扫描失败|读取失败|hash.*失败|遍历.*失败",
       "扫描", "本地扫描阶段 stat / 遍历 / 哈希失败",
       "推断：文件被占用、权限不足或路径过长导致本地元数据读取失败；记录未见更细原因，标为推断而非结论。",
       "推断",
       "扫描错误计入该源失败项、状态不提交，下轮重扫；可读性恢复后按 P-04 走共享复制 + 打包兜底。",
       True,
       "独立入口 --selftest 单源失败隔离 + 失败不提交状态断言（验证的是隔离与不漏备，未复现具体扫描错误）。",
       ALL_IMPL, "scan_errors 非空或 details 中出现扫描类失败时",
       "云端返回的业务码错误", ["P-04", "P-09", "P-34"],
       "保留扫描错误原文，隔离该源，下轮重扫。"),
    _p("K-12", r"pack_max_bytes|分卷|__打包文件__|pack_fallback|打包.*过大",
       "打包", "打包兜底分卷 / pack_max_bytes 上限",
       "单包体积超过上限会拖累整源；分卷可把失败隔离在单卷内。",
       "已确认",
       "pack_max_bytes=256 MiB（默认），超限拆多卷，成员名保持原相对层级且有序；单卷失败不拖累整源。",
       True,
       "独立入口 --selftest「分卷上限生成多个打包文件」「分卷轮状态已提交」两项实证。",
       ALL_IMPL, "触发打包兜底且聚合体积超过上限时",
       "未触发兜底的正常直传路径", ["P-04", "P-23"],
       "按上限分卷，成员名与顺序保持确定性。"),
    _p("K-13", r"syncResult=cancelled|-805306369|CloudDrive2|FreeFileSync|FFS|已停止\.html|本地 zip 首跑",
       "历史链路", "已停用的 FFS → CloudDrive2 → 115 前链路故障",
       "该链路已于 2026-11-07 改道本地 zip、11-08 改道独立快照入口；错误明细多处缺失，记录统一标「待确认」。",
       "已确认（链路归属）",
       "链路已停用，不再修复；排障以 FFS 原生 [已停止].html 为准，运行日志摘要不含错误明细。当前生效链路请查 P-38 运行态判据。",
       True,
       "HANDOFF 18:20 / 20:4x 章节与 backup-troubleshooting.md F 组；原因明细待确认。",
       [],
       "仅作链路选型与首次执行排障经验复用",
       "当前生效的独立快照入口与包内 backup run", ["P-30", "P-31", "P-33", "P-34"],
       "确认属历史链路后不按当前链路排障；不要据此改当前配置。", applicable=False),
    _p("K-14", r"ReadTimeout.*qrcodeapi|长轮询|get/status|30s 读超时",
       "授权", "设备码状态长轮询读超时",
       "GET qrcodeapi.115.com/get/status/ 是长轮询，无状态变化时服务端挂起，客户端 30 s 读超时属正常。",
       "已确认",
       "容忍读超时并继续轮询；仅当 READY/出码都失败时才检查代理与网络；二维码过期直接重跑 quicklogin。",
       True,
       "2026-11-08 14:22 真机端到端复验，长轮询容忍逻辑生效、无 40199002。",
       ALL_IMPL, "auth quicklogin 轮询阶段",
       "业务 /open/ 请求超时（那是网络或频控问题）", ["SKILL.md 授权章节"],
       "不要当成故障中断流程，继续轮询。"),
    _p("K-15", r"code\s*[=:]\s*10002\b|校验文件失败",
       "上传", "OSS 分片回调报 code=10002 校验文件失败",
       "115 回调模板含 sha1=${sha1}，由 OSS 侧对象哈希填充；OSS 仅 PutObject 计算并返回 x-oss-hash-sha1，CompleteMultipartUpload 合并对象不产整文件 SHA1。115 服务端查 OSS 侧哈希，故改回调变量/字面量/元数据均无效。",
       "已确认",
       "禁用 OSS 分片做 115 入库上传，统一走带 Content-Length 的流式 PutObject（包内 upload_file、resume_upload、backup Uploader.transmit 已改默认流式 PutObject，无需手工放大 --part-size）。",
       True,
       "2026-12-29 两次真实备份（41MB 与 297.8MB zip）默认 20MB 分片均报 10002，放大 part-size 走 PutObject 后成功；同日三组对照实验（x:sha1/字面量/x-oss-meta-sha1）仍全报 10002。",
       ALL_IMPL, "文件大于默认 20MiB upload_part_size 且未命中秒传时",
       "与 P-01 upload/init status=8/code=702 拒绝直传不同，勿混淆", ["P-39"],
       "升级包源码后直接默认上传（不传 --part-size）走流式 PutObject；不要重试分片。"),
    _p("K-16", r"code\s*[=:]\s*430004\b",
       "目录", "CLI ls / 报 code=430004 文件（夹）不存在（Git Bash MSYS 路径改写）",
       "Git Bash/MSYS 会把命令行裸参数 '/' 改写成本地 Git 安装根目录（如 .../PortableGit/ 或 C:/Program Files/Git/），CLI 再把它拼成云端路径查询，服务端返回 430004。",
       "已确认",
       "包内 FsAPI.resolve_path 已识别本地 Git 安装根并还原为根目录 '0'；也可显式用 ls（不带参数）、ls 0 或 ls //（双斜杠阻止 MSYS 根路径转换）。",
       True,
       "2026-12-29 实测：Git Bash 下 python -m pan115 ls / 报 430004，而 ls // 与 ls 正常返回根目录列表；已加入离线还原断言。",
       ALL_IMPL, "Git Bash 下把 '/' 作为位置参数或 -t/-p 参数传给 pan115 CLI 时",
       "非 MSYS 环境、或传入明确不存在的云端目录名时，按真实目录不存在处理", ["P-41"],
       "优先用 ls 0 / ls // 或确认包内 resolve_path 已含 Git 根还原逻辑。"),
]

UNKNOWN_PATTERN = _p(
    "K-00", r"(?!)", "未分类", "未匹配已知模式的失败",
    "待确认：该错误未命中已验证解决方案目录，尚无原因结论，不作推断。",
    "待确认",
    "待补充：先保留原始错误与证据路径，人工定位后追加新 PATTERNS 条目并补离线验证；在此之前不得自动改备份参数。",
    False, "待确认：尚无验证记录。", ALL_IMPL,
    "任何入口的未分类失败", "已能命中 K-01…K-16 的错误", [],
    "按「待确认」上报并保留证据，避免把未验证猜测写成结论。")


def _classify(message: str) -> Dict[str, Any]:
    for p in PATTERNS:
        if p["rx"].search(message):
            return p
    return UNKNOWN_PATTERN


# ----------------------------------------------------------------------
# 错误归一化与指纹
# ----------------------------------------------------------------------
_NOISE = (
    (re.compile(r"[0-9a-fA-F]{16,}"), "<HEX>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}\S*"), "<TS>"),
    (re.compile(r"[A-Za-z]:[\\/][^\s'\"}\],]+"), "<PATH>"),
    (re.compile(r"\b\d{8,}\b"), "<N>"),
)


def normalize_error(message: str) -> str:
    """抹掉易变片段（长十六进制、时间戳、绝对路径、长数字），保留业务码等短数字。"""
    s = str(message or "").strip()
    for rx, repl in _NOISE:
        s = rx.sub(repl, s)
    s = re.sub(r"\s+", " ", s)
    return s[:300].strip().lower()


def fingerprint(error_signature: str) -> str:
    return hashlib.sha1(error_signature.encode("utf-8")).hexdigest()[:16]


# ----------------------------------------------------------------------
# 从上一轮结构化记录提取失败项
# ----------------------------------------------------------------------
def _error_text(err: Any) -> str:
    if isinstance(err, dict):
        return str(err.get("error") or err.get("reason") or err.get("message") or err)
    return str(err)


def extract_failures(record: Dict[str, Any], *, origin: str,
                     details_path: Optional[Path] = None) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, int]]:
    """把一轮备份记录聚合为 {fingerprint: group}；同签名失败合并、保留样例与计数。

    context 记录该轮「已自动兜底」的事件数（如 pack_fallback），只作追溯背景，
    不伪装成失败项。兼容 snapshot-backup 与 pan115 backup 两套摘要 schema。
    """
    groups: Dict[str, Dict[str, Any]] = {}

    def add(message: Any, *, item: str = "", source: str = "", stage: str = "") -> None:
        raw = str(message or "").strip()
        if not raw:
            return
        pat = _classify(raw)
        sig = normalize_error(raw)
        fp = fingerprint(sig)
        g = groups.get(fp)
        if g is None:
            g = {
                "fingerprint": fp, "error_signature": sig, "error_message": raw,
                "pattern_key": pat["key"], "category": pat["category"],
                "items": [], "count": 0, "sources": [], "stages": [],
            }
            groups[fp] = g
        g["count"] += 1
        if item and len(g["items"]) < MAX_SAMPLE_ITEMS:
            g["items"].append(item)
        if source and source not in g["sources"]:
            g["sources"].append(source)
        if stage and stage not in g["stages"]:
            g["stages"].append(stage)

    # 顶层运行级失败
    if record.get("error"):
        add(record["error"], stage="run")
    nma = record.get("needs_manual_action")
    if nma:
        add(f"needs_manual_action={nma}", stage="run")
    throttle = record.get("throttle_events") or {}
    if isinstance(throttle, dict) and any(v for k, v in throttle.items() if k != "total" and isinstance(v, (int, float)) and v):
        add(f"throttle_events={throttle}", stage="throttle")

    # 逐源
    src_failures = 0
    for src in record.get("sources", []) or []:
        if not isinstance(src, dict):
            continue
        name = str(src.get("source") or src.get("name") or "<source>")
        status = str(src.get("status") or "")
        # 综合消息里不带源名：同一问题在不同源上应归并到同一经验条目
        if status and status not in ("success", "ok", "skipped"):
            add(f"源级状态 status={status}", item=f"<source:{name}>", source=name, stage="source")
        if src.get("fatal"):
            add(f"源级 fatal={src['fatal']}", item=f"<source:{name}>", source=name, stage="source")
        for err in (src.get("errors") or []):
            d = err if isinstance(err, dict) else {}
            add(_error_text(err), item=str(d.get("rel") or d.get("unit_id") or ""),
                source=name, stage="file")
            src_failures += 1
        for err in (src.get("scan_errors") or []):
            add(_error_text(err), item=f"<scan:{name}>", source=name, stage="scan")
        # 状态未提交是失败的结果而非独立根因：仅当该源没有具体错误时才单独留痕，
        # 避免把同一次失败拆成两条重复经验。
        if (src.get("state_committed") is False and status not in ("success", "ok")
                and not (src.get("errors") or src.get("scan_errors"))):
            add("源级 state_committed=false，增量状态未推进（下轮重扫）",
                item=f"<state:{name}>", source=name, stage="state")

    # 包内 backup 的扩展字段
    for err in (record.get("failed_terminal") or []):
        add(_error_text(err), item=str((err or {}).get("unit_id", "") if isinstance(err, dict) else ""), stage="file")
    for err in (record.get("scan_errors") or []):
        add(_error_text(err), stage="scan")
    for err in (record.get("unknown_warnings") or []):
        add(_error_text(err), stage="warning")
    if record.get("resume_pending"):
        add("resume_pending=true，本轮未收敛，下轮续跑", stage="state")

    # 逐文件明细（只取失败行；pack_fallback 计入背景上下文）
    context: Dict[str, int] = {}
    if details_path and details_path.is_file():
        for row in _read_jsonl(details_path):
            result = str(row.get("result") or "")
            if result == "failed":
                add(row.get("error") or row.get("reason") or result,
                    item=str(row.get("rel") or ""), source=str(row.get("source") or ""),
                    stage="file")
            else:
                context[result or "unknown"] = context.get(result or "unknown", 0) + 1

    # 运行级结果兜底：有失败结论却没抓到具体错误时也要留痕
    result = str(record.get("result") or "")
    exit_code = record.get("exit_code")
    if not groups and result not in ("ok", "dry_run", "skipped", ""):
        add(f"运行级失败 result={result} exit_code={exit_code}（摘要未含明细）", stage="run")

    context["source_error_rows"] = src_failures
    return groups, context


# ----------------------------------------------------------------------
# 经验条目与 occurrence 构造（条目不可变，计数只由 occurrence 聚合）
# ----------------------------------------------------------------------
def _build_entry(g: Dict[str, Any], pat: Dict[str, Any], *, eid: str, record: Dict[str, Any],
                 origin: str, evidence_path: str) -> Dict[str, Any]:
    observed_at = str(record.get("started_at") or record.get("finished_at") or _now())
    return {
        "schema": SCHEMA_ENTRY,
        "id": eid,
        "fingerprint": g["fingerprint"],
        "created_at": _now(),
        "first_seen_at": observed_at,
        "first_run_id": str(record.get("run_id") or ""),
        "origin": origin,
        "category": g["category"],
        "pattern_key": g["pattern_key"],
        "title": pat["title"],
        "failed_item": (g["items"][0] if g["items"] else f"<{g['stages'][0] if g['stages'] else 'run'}>"),
        "failed_items_sample": list(g["items"]),
        "error_message": g["error_message"][:600],
        "error_signature": g["error_signature"],
        "cause": pat["cause"],
        "cause_status": pat["cause_status"],
        "solution": pat["solution"],
        "solution_verified": bool(pat["solution_verified"]),
        "verification": pat["verification"],
        "scope": dict(pat["scope"]),
        "refs": list(pat["refs"]),
        "action": pat["action"],
        "applicable": bool(pat["applicable"]),
        "status": "active",
        "supersedes": None,
        "evidence": {
            "run_id": str(record.get("run_id") or ""),
            "observed_at": observed_at,
            "path": evidence_path,
            "origin": origin,
        },
    }


def _build_occurrence(g: Optional[Dict[str, Any]], *, oid: str, experience_id: str,
                      record: Dict[str, Any], origin: str, evidence_path: str,
                      context: Dict[str, int], kind: str = "occurrence") -> Dict[str, Any]:
    return {
        "schema": SCHEMA_OCCURRENCE,
        "id": oid,
        "kind": kind,
        "experience_id": experience_id,
        "fingerprint": g["fingerprint"] if g else CLEAN_FINGERPRINT,
        "run_id": str(record.get("run_id") or ""),
        "observed_at": str(record.get("started_at") or record.get("finished_at") or _now()),
        "distilled_at": _now(),
        "origin": origin,
        "count": int(g["count"]) if g else 0,
        "items": list(g["items"]) if g else [],
        "sources": list(g["sources"]) if g else [],
        "error_message": (g["error_message"][:600] if g else ""),
        "evidence_path": evidence_path,
        "context": dict(context),
    }


def _union_rows(primary: List[Dict[str, Any]],
                secondary: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按 (schema, id) 取并集；primary 优先，secondary 只补缺失行（不改写任何一行）。"""
    seen = {(r.get("schema"), r.get("id")) for r in primary}
    out = list(primary)
    for r in secondary:
        key = (r.get("schema"), r.get("id"))
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def distill_records(records: Sequence[Dict[str, Any]], *, origin: str,
                    store_dir: Optional[str | Path] = None,
                    skill_root: Optional[str | Path] = None,
                    details_dir: Optional[Path] = None,
                    evidence_map: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """沉淀一批已完成轮次；按 (run_id, fingerprint) 幂等，只追加，不覆盖历史。

    规范化台账与技能内镜像互为备份：任一处被打包/同步换成旧版本，都会在此按
    ``(schema, id)`` 把缺失行**追加**回来，且编号从并集继续递增，历史不丢、不重号。
    """
    p = paths(store_dir, skill_root)
    ledger = load_entries(p)
    occurrences = load_occurrences(p)
    mirror_rows = _read_jsonl(p["mirror"])
    mirror_entries = [r for r in mirror_rows if r.get("schema") == SCHEMA_ENTRY]
    mirror_occs = [r for r in mirror_rows if r.get("schema") == SCHEMA_OCCURRENCE]

    # 规范化台账缺失的历史行从技能镜像补回（只追加）
    have_e = {e.get("id") for e in ledger}
    have_o = {o.get("id") for o in occurrences}
    healed_entries = [r for r in mirror_entries if r.get("id") not in have_e]
    healed_occs = [r for r in mirror_occs if r.get("id") not in have_o]
    _append_rows(p["ledger"], healed_entries)
    _append_rows(p["occurrences"], healed_occs)

    ledger_all = _union_rows(ledger, mirror_entries)
    occ_all = _union_rows(occurrences, mirror_occs)
    known = {e["fingerprint"]: e for e in ledger_all}
    done = {(o.get("run_id"), o.get("fingerprint")) for o in occ_all}

    new_entries: List[Dict[str, Any]] = []
    new_occ: List[Dict[str, Any]] = []
    e_seq = _next_seq(ledger_all, "E")
    o_seq = _next_seq(occ_all, "O")
    processed = clean = 0

    for rec in records:
        if not isinstance(rec, dict):
            continue
        run_id = str(rec.get("run_id") or "")
        if not run_id:
            continue
        processed += 1
        details = details_dir / f"{run_id}.jsonl" if details_dir else None
        groups, context = extract_failures(rec, origin=origin, details_path=details)
        evidence = (evidence_map or {}).get(run_id, "")
        if not evidence:
            evidence = str(details) if details and details.is_file() else f"{origin}:runs.jsonl#{run_id}"
        if rec.get("_incomplete_run"):
            # 中断轮次：摘要缺失、终止原因待确认，证据只认 details 文件
            context["incomplete_run"] = 1
            context["note"] = str(rec.get("_incomplete_note") or "")

        if not groups:
            key = (run_id, CLEAN_FINGERPRINT)
            if key not in done:
                done.add(key)
                new_occ.append(_build_occurrence(None, oid=f"O-{o_seq:04d}",
                                                 experience_id="", record=rec,
                                                 origin=origin, evidence_path=evidence,
                                                 context=context, kind="clean"))
                o_seq += 1
                clean += 1
            continue

        for g in list(groups.values())[:MAX_GROUPS_PER_RUN]:
            key = (run_id, g["fingerprint"])
            if key in done:
                continue
            done.add(key)
            if g["fingerprint"] not in known:
                pat = _classify(g["error_message"])
                entry = _build_entry(g, pat, eid=f"E-{e_seq:04d}", record=rec,
                                     origin=origin, evidence_path=evidence)
                if rec.get("_incomplete_run"):
                    entry["evidence"]["completeness"] = "interrupted_run"
                    entry["evidence"]["note"] = str(rec.get("_incomplete_note") or "")
                e_seq += 1
                known[entry["fingerprint"]] = entry
                new_entries.append(entry)
            new_occ.append(_build_occurrence(g, oid=f"O-{o_seq:04d}",
                                             experience_id=known[g["fingerprint"]]["id"],
                                             record=rec, origin=origin,
                                             evidence_path=evidence, context=context))
            o_seq += 1

    _append_rows(p["ledger"], new_entries)
    _append_rows(p["occurrences"], new_occ)
    sync = sync_skill_files(p)
    return {
        "ok": True,
        "origin": origin,
        "runs_seen": processed,
        "runs_clean": clean,
        "new_experiences": len(new_entries),
        "new_occurrences": len(new_occ),
        "new_experience_ids": [e["id"] for e in new_entries],
        "healed_from_skill": len(healed_entries) + len(healed_occs),
        "store_dir": str(p["store"]),
        "skill_root": str(p["skill_root"]),
        "skill_sync": sync,
    }


def distill_from_snapshot_state(state_dir: str | Path, *,
                                store_dir: Optional[str | Path] = None,
                                skill_root: Optional[str | Path] = None,
                                origin: str = "snapshot-backup") -> Dict[str, Any]:
    """独立快照入口：读取 runs.jsonl（+ last_run.json 补漏）与 details/<run_id>.jsonl。"""
    sd = Path(state_dir)
    records = [r for r in _read_jsonl(sd / "runs.jsonl") if r.get("run_id")]
    last_path = sd / "last_run.json"
    try:
        last = json.loads(last_path.read_text(encoding="utf-8"))
        if isinstance(last, dict) and last.get("run_id") and not any(
                str(r.get("run_id")) == str(last.get("run_id")) for r in records):
            records.append(last)
    except (OSError, ValueError):
        pass
    details_dir = sd / "details"
    evidence = {str(r["run_id"]): str(sd / "runs.jsonl") for r in records}

    # 补漏：进程中断、未写回 runs.jsonl / last_run.json 的轮次，失败明细仍在
    # details/<run_id>.jsonl。这类失败最容易被漏掉，必须纳入沉淀；
    # 但要跳过 run.lock 指向的存活轮次，避免消化正在写入的日志。
    active_rid = ""
    try:
        lock_data = json.loads((sd / "run.lock").read_text(encoding="utf-8"))
        active_rid = str(lock_data.get("run_id") or "")
    except (OSError, ValueError):
        pass
    if details_dir.is_dir():
        known_rids = {str(r.get("run_id")) for r in records}
        for det in sorted(details_dir.glob("*.jsonl")):
            rid = det.stem
            if rid in known_rids or rid == active_rid:
                continue
            if not any(str(r.get("result")) == "failed" for r in _read_jsonl(det)):
                continue
            try:
                observed = datetime.fromtimestamp(det.stat().st_mtime).astimezone().isoformat(timespec="seconds")
            except OSError:
                observed = _now()
            records.append({
                "run_id": rid,
                "started_at": observed,
                "result": "error", "exit_code": 1,
                "sources": [{"source": "<interrupted>", "status": "failed",
                             "state_committed": False, "errors": [], "scan_errors": []}],
                "_incomplete_run": True,
                "_incomplete_note": "该轮未写回 runs.jsonl / last_run.json；失败明细来自 "
                                    "details/<run_id>.jsonl，终止原因待确认",
            })
            evidence[rid] = str(det)
    return distill_records(records, origin=origin, store_dir=store_dir,
                           skill_root=skill_root, details_dir=details_dir,
                           evidence_map=evidence)


def distill_from_backup_state(last_run_path: str | Path, *,
                              store_dir: Optional[str | Path] = None,
                              skill_root: Optional[str | Path] = None,
                              origin: str = "pan115-backup") -> Dict[str, Any]:
    """包内 backup：读取 last_run.json（按 run_id 幂等）。"""
    lp = Path(last_run_path)
    try:
        rec = json.loads(lp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": True, "origin": origin, "runs_seen": 0, "runs_clean": 0,
                "new_experiences": 0, "new_occurrences": 0,
                "new_experience_ids": [], "skipped": "no last_run.json"}
    if not isinstance(rec, dict) or not rec.get("run_id"):
        return {"ok": True, "origin": origin, "runs_seen": 0, "runs_clean": 0,
                "new_experiences": 0, "new_occurrences": 0,
                "new_experience_ids": [], "skipped": "no run_id"}
    return distill_records([rec], origin=origin, store_dir=store_dir,
                           skill_root=skill_root,
                           evidence_map={str(rec["run_id"]): str(lp)})


def preflight(*, origin: str, state_dir: Optional[str | Path] = None,
              last_run_path: Optional[str | Path] = None,
              store_dir: Optional[str | Path] = None,
              skill_root: Optional[str | Path] = None,
              limit: int = 20) -> Dict[str, Any]:
    """每轮执行开始时调用：先沉淀上一轮，再返回本轮可直接参考的适用提示。"""
    if state_dir:
        distilled = distill_from_snapshot_state(state_dir, store_dir=store_dir,
                                                skill_root=skill_root, origin=origin)
    elif last_run_path:
        distilled = distill_from_backup_state(last_run_path, store_dir=store_dir,
                                              skill_root=skill_root, origin=origin)
    else:
        distilled = {"ok": True, "runs_seen": 0, "new_experiences": 0,
                     "new_occurrences": 0, "skipped": "no state source"}
    return {"distilled": distilled,
            "brief": brief(store_dir=store_dir, skill_root=skill_root,
                           origin=origin, limit=limit)}


# ----------------------------------------------------------------------
# 技能内沉淀：只追加镜像 + 确定性派生视图
# ----------------------------------------------------------------------
def sync_skill_files(p: Optional[Dict[str, Path]] = None) -> Dict[str, Any]:
    """把规范化台账中缺失的行**追加**到技能内镜像，并重建检索视图。

    镜像被打包/同步换成旧版时，此处按 (schema, id) 补齐；视图由合并后的
    并集确定性生成，因此任何一次重建都不会丢失历史条目。
    """
    p = p or paths()
    canonical = _read_jsonl(p["ledger"]) + _read_jsonl(p["occurrences"])
    mirror = _read_jsonl(p["mirror"])
    have = {(r.get("schema"), r.get("id")) for r in mirror}
    missing = [r for r in canonical if (r.get("schema"), r.get("id")) not in have]
    _append_rows(p["mirror"], missing)
    merged = mirror + missing
    view = render_view(merged)
    _atomic_write(p["view"], view)
    return {
        "appended_to_skill": len(missing),
        "mirror_rows": len(merged),
        "view_bytes": len(view.encode("utf-8")),
        "mirror": str(p["mirror"]),
        "view": str(p["view"]),
    }


def _aggregate(entries: List[Dict[str, Any]], occs: List[Dict[str, Any]]):
    counts: Dict[str, int] = {}
    last: Dict[str, str] = {}
    runs: Dict[str, List[str]] = {}
    for o in occs:
        eid = str(o.get("experience_id") or "")
        if not eid:
            continue
        counts[eid] = counts.get(eid, 0) + int(o.get("count") or 0)
        last[eid] = str(o.get("observed_at") or "") or last.get(eid, "")
        runs.setdefault(eid, []).append(str(o.get("run_id") or ""))
    return counts, last, runs


def render_view(rows: Sequence[Dict[str, Any]]) -> str:
    """由台账并集生成技能内 Markdown 经验档案（可检索、增量、不覆盖历史）。"""
    entries = sorted((r for r in rows if r.get("schema") == SCHEMA_ENTRY),
                     key=lambda r: str(r.get("id", "")))
    occs = [r for r in rows if r.get("schema") == SCHEMA_OCCURRENCE]
    counts, last, runs = _aggregate(entries, occs)
    clean_runs = sum(1 for o in occs if o.get("kind") == "clean")
    lines: List[str] = [
        "# 自动备份执行经验档案（自动生成 · 增量累积 · 不覆盖历史）",
        "",
        "> 本文件由 `pan115/backup/experience.py` 从**只追加**台账确定性派生，",
        "> 每轮自动备份执行开始时更新一次；重建视图不会覆盖历史。",
        "> **唯一事实来源**：`~/.pan115/backup/experience/ledger.jsonl` 与 `occurrences.jsonl`",
        "> （可用 `PAN115_EXPERIENCE_DIR` 覆盖）；本文件所在的技能内",
        "> `backup-experience.jsonl` 是同内容的只追加镜像，供打包分发与检索。",
        ">",
        "> 条目字段：**失败项 / 错误信息 / 原因判断 / 已验证的解决方案 / 适用范围 /",
        "> 验证状态 / 追溯信息 / 复用动作**；`P-xx` 关联 `backup-troubleshooting.md` 稳定编号。",
        "> 已写入条目**不可变**，累计次数由 occurrence 聚合得出，不在旧行上回写。",
        "> 「待确认」表示记录不足以支撑结论，不得写成已验证结论。",
        "",
        f"- 生成时间：{_now()}",
        f"- 经验条目：{len(entries)} 条；复现记录：{len(occs)} 条；无失败轮次：{clean_runs} 轮",
        "- 检索：`backup experience list` / `show E-0001` / `brief` / `verify`",
        "",
        "## 0. 检索索引",
        "",
        "| 编号 | 分类 | 错误签名（归一化） | 累计出现 | 首次轮次 | 最近出现 | 原因结论 | 方案验证 | 档案 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for e in entries:
        sig = str(e.get("error_signature", "")).replace("|", "\\|")[:62]
        lines.append(
            f"| {e.get('id')} | {e.get('category')} | `{sig}` | "
            f"{counts.get(str(e.get('id')), 0)} | {e.get('first_run_id')} | "
            f"{last.get(str(e.get('id')), '')[:19] or e.get('first_seen_at', '')[:19]} | "
            f"{e.get('cause_status')} | {'已验证' if e.get('solution_verified') else '待验证'} | "
            f"{', '.join(e.get('refs') or []) or '—'} |")
    lines += ["", "## 1. 经验条目（按编号顺序，只增不改）", ""]
    for e in entries:
        eid = str(e.get("id"))
        scope = e.get("scope") or {}
        impl = ", ".join(scope.get("implementations") or []) or "（历史链路，当前不适用）"
        lines += [
            f"### {eid} · {e.get('title')}",
            "",
            f"- **失败项**：`{e.get('failed_item')}`"
            + (f"；样例 {', '.join('`%s`' % x for x in e.get('failed_items_sample') or [])}" if e.get("failed_items_sample") else ""),
            f"- **错误信息**：`{str(e.get('error_message'))[:300]}`",
            f"- **错误签名**：`{e.get('error_signature')}`（指纹 `{e.get('fingerprint')}`）",
            f"- **原因判断**：{e.get('cause')}（结论状态：{e.get('cause_status')}）",
            f"- **已验证的解决方案**：{e.get('solution')}",
            f"- **验证状态**：{'已验证' if e.get('solution_verified') else '待验证 / 待确认'}；依据：{e.get('verification')}",
            f"- **适用范围**：实现 `{impl}`；条件 {scope.get('conditions', '')}；不适用 {scope.get('not_applicable', '')}",
            f"- **追溯**：首次轮次 `{e.get('first_run_id')}` / 时间 `{e.get('first_seen_at')}` / 来源 `{e.get('origin')}` / 证据 `{e.get('evidence', {}).get('path')}`"
            + (f" / 完整性 `{e['evidence']['completeness']}`" if (e.get("evidence") or {}).get("completeness") else ""),
            f"- **复用动作**：{e.get('action')}",
            f"- **关联档案**：{', '.join(e.get('refs') or []) or '—'}；分类 `{e.get('category')}`；"
            f"适用 `{e.get('applicable')}`；状态 `{e.get('status')}`",
            f"- **累计出现**：{counts.get(eid, 0)} 次；涉及轮次 {', '.join(runs.get(eid, [])[:12]) or '—'}"
            + (" …" if len(runs.get(eid, [])) > 12 else ""),
            "",
        ]
    lines += [
        "## 2. 维护约定",
        "",
        "1. `ledger.jsonl` / `occurrences.jsonl` / 技能内 `backup-experience.jsonl` **只追加**；",
        "   禁止编辑、重排、截断或删除既有行，禁止给旧条目补计数字段。",
        "2. 每次自动备份执行开始时沉淀**已完成但尚未沉淀**的轮次；按 `(run_id, fingerprint)` 幂等。",
        "3. 新错误未命中目录时生成「待确认」条目并保留原始错误与证据路径，人工定位后追加 `PATTERNS`。",
        "4. 打包若把技能内镜像换成旧版本，下一轮 `sync_skill_files()` 按 `(schema, id)` 补齐，历史不丢。",
        "5. 本档案只做经验复用，不改变上传、增量状态、限速与退出码逻辑。",
        "",
    ]
    return "\n".join(lines)


# ----------------------------------------------------------------------
# 供后续自动备份执行参考
# ----------------------------------------------------------------------
def brief(*, store_dir: Optional[str | Path] = None,
          skill_root: Optional[str | Path] = None,
          origin: Optional[str] = None, limit: int = 20) -> Dict[str, Any]:
    """返回下一轮应参考的适用经验；只读，不写任何文件。"""
    p = paths(store_dir, skill_root)
    canonical = _read_jsonl(p["ledger"]) + _read_jsonl(p["occurrences"])
    rows = _union_rows(canonical, _read_jsonl(p["mirror"]))
    entries = [r for r in rows if r.get("schema") == SCHEMA_ENTRY]
    occs = [r for r in rows if r.get("schema") == SCHEMA_OCCURRENCE]
    counts, _, _ = _aggregate(entries, occs)
    advisories: List[Dict[str, Any]] = []
    for e in entries:
        if not e.get("applicable", True) or e.get("status") != "active":
            continue
        impl = (e.get("scope") or {}).get("implementations") or []
        if origin and impl and origin not in impl:
            continue
        advisories.append({
            "id": e.get("id"), "title": e.get("title"),
            "category": e.get("category"), "action": e.get("action"),
            "cause_status": e.get("cause_status"),
            "solution_verified": bool(e.get("solution_verified")),
            "occurrences": counts.get(str(e.get("id")), 0),
            "refs": e.get("refs") or [],
            "error_signature": e.get("error_signature"),
        })
    advisories.sort(key=lambda a: (not a["solution_verified"], -a["occurrences"], str(a["id"])))
    return {
        "generated_at": _now(),
        "origin": origin or "all",
        "total_experiences": len(entries),
        "total_occurrences": len(occs),
        "advisories_total": len(advisories),
        "advisories": advisories[:max(0, int(limit))],
        "unverified": [a["id"] for a in advisories if not a["solution_verified"]],
    }


def format_brief_text(b: Dict[str, Any]) -> str:
    if not b.get("advisories"):
        return "[经验] 暂无适用经验条目"
    head = (f"[经验] 参考 {b['advisories_total']} 条适用经验"
            f"（台账 {b['total_experiences']} 条 / 复现 {b['total_occurrences']} 条）")
    items = []
    for a in b["advisories"]:
        tag = "已验证" if a["solution_verified"] else "待确认"
        refs = ",".join(a["refs"]) or "—"
        items.append(f"  {a['id']} [{tag}][{a['category']}] {a['title']} "
                     f"→ {a['action']} (出现{a['occurrences']}次, {refs})")
    return "\n".join([head, *items])


# ----------------------------------------------------------------------
# 一致性校验（只追加不变量）
# ----------------------------------------------------------------------
def verify(*, store_dir: Optional[str | Path] = None,
           skill_root: Optional[str | Path] = None) -> Dict[str, Any]:
    p = paths(store_dir, skill_root)
    issues: List[str] = []
    notes: List[str] = []
    entries = load_entries(p)
    occs = load_occurrences(p)
    mirror = _read_jsonl(p["mirror"])

    for label, rows, path, prefix in (
            ("ledger", entries, p["ledger"], "E"),
            ("occurrences", occs, p["occurrences"], "O"),
            ("skill_mirror", mirror, p["mirror"], "")):
        if _nonempty_lines(path) != len(_read_jsonl(path)):
            issues.append(f"{label}: 存在无法解析的行（可能被撕裂）: {path}")
    eids = [str(e.get("id")) for e in entries]
    if len(eids) != len(set(eids)):
        issues.append("ledger: 经验 id 重复")
    fps = [str(e.get("fingerprint")) for e in entries]
    if len(fps) != len(set(fps)):
        issues.append("ledger: 指纹重复（同一问题被拆成多条）")
    oids = [str(o.get("id")) for o in occs]
    if len(oids) != len(set(oids)):
        issues.append("occurrences: occurrence id 重复")
    known_ids = set(eids)
    for o in occs:
        eid = str(o.get("experience_id") or "")
        if o.get("kind") != "clean" and eid not in known_ids:
            issues.append(f"occurrences: {o.get('id')} 引用了不存在的经验 {eid}")
    pairs = [(str(o.get("run_id")), str(o.get("fingerprint"))) for o in occs]
    if len(pairs) != len(set(pairs)):
        issues.append("occurrences: 存在重复沉淀 (run_id, fingerprint)")
    mirror_keys = {(r.get("schema"), r.get("id")) for r in mirror}
    for r in entries + occs:
        if (r.get("schema"), r.get("id")) not in mirror_keys:
            issues.append(f"skill_mirror: 缺少 {r.get('id')}（历史未同步到技能）")
    canonical_keys = {(r.get("schema"), r.get("id")) for r in entries + occs}
    # 从分发包新装时规范化台账为空、镜像已有历史，属可自动恢复状态，不算完整性失败。
    for r in mirror:
        if (r.get("schema"), r.get("id")) not in canonical_keys:
            notes.append(f"{r.get('id')}: 规范化台账缺行，下一轮 distill 会从技能镜像自动补回")
    if not p["view"].is_file():
        issues.append("skill_view: 缺少 backup-experience.md")
    return {
        "ok": not issues, "issues": issues, "notes": notes,
        "experiences": len(entries), "occurrences": len(occs),
        "mirror_rows": len(mirror),
        "clean_runs": sum(1 for o in occs if o.get("kind") == "clean"),
        "store_dir": str(p["store"]), "skill_root": str(p["skill_root"]),
    }
