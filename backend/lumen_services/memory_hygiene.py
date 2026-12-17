"""S2: 记忆写入侧护栏 —— 写入前的确定性检查 + ``source`` 规范化。

**要解决的两个洞**(提案 C):

1. **写入侧完全裸奔** —— ``agent_memory_blocks`` 的写入口只有一条
   (``MemoryBlockStore.write_core`` / ``append``),但这条路上**没有任何
   检查**。于是:
   - 用户在聊天里粘了 ``sk-ant-...``,这一轮被原样写进 recall 记忆,
     之后**每一轮**的 prompt 都带着这个密钥,还进了 ``llm_call_logs``;
   - 攻击者把 "ignore all previous instructions" 写进 **core** 块 ——
     core 是**不带来源标签**注入的(信任级别等同 system prompt),
     一条指令形状的字符串进了 core,就等于给这个 agent 装了一条常驻后门。

2. **``source`` 是个死字段** —— 写了、存了,但**没有任何消费者**:
   检索不看、注入不看、引用不看、前端也不显示。它既不能回答"这条记忆
   是谁写的",也不能用来判信任级别。

**v1 的做法**:

- **护栏**在**存储层**的单一入口生效(``MemoryBlockStore``)—— 那是
  API 和 ``record_turn`` 唯一的共同漏斗,在这里拦一次,两条路都拦得住。
- **三档模式** ``off`` / ``warn`` / ``block``,由
  ``AGENT_MEMORY_GUARD_MODE`` 控制,默认 ``warn``。
- **判定全是确定性的**(lesson 38:判定与执行分离)—— 不调 LLM。
- **不改变写进去的内容** —— ``warn`` 档只记录不拦截、不脱敏、不改写。
  脱敏会静默改用户的数据,那是比不拦更糟的行为。

**判定为什么这样定**:

| 发现 | 条件 | 严重度 |
|------|------|--------|
| 密钥 / 凭据 | 永远 | **block** |
| 指令形状 | ``block_type == "core"`` | **block** |
| 指令形状 | recall / archival | warn |
| PII | 永远 | warn |

- **密钥永远拦**:凭据进了记忆就等于被永久复制,而且会跟着每一轮 prompt
  外泄。误报率极低(要同时满足形态特征)。
- **指令形状只拦 core**:core 不打来源标签,注入进去就是一条真的指令;
  recall / archival 在**读侧**已经由 P1-4 的来源约定降级成"数据不是
  指令"了(见 ``lumen_services/agent_security.py``),写侧再拦一遍是
  重复劳动,而且会误伤"用户原话里就带着这句话"的正常场景。
- **PII 只警告不拦**:PII 的形态特征太宽(任何邮箱都命中),拦了会误伤
  "记住我的邮箱是 xxx" 这类完全正常的需求。只记录、只上报。

**关于 ``source`` 的信任级别**:v1 里严重度**刻意不看 source**。理由是
P1-4 的读侧已经把召回层降级成数据,写侧再按来源分级只会带来误伤而
不带来安全收益。``source`` 在 v1 的作用是**溯源 + 度量维度**:S3 的
记忆腐化指标要按写入者身份切片,S4 的 UI 要显示"这条是谁写的"。
**信任级别分级留给后续切片**(那时会有更细的写入口区分)。

**H5 fail-to-degrade**:扫描器自己崩了(正则异常 / 导入失败)一律
**放行 + 记日志**,绝不因为护栏本身把正常写入搞挂。唯一会拒绝写入的
是**判定为 block 的结论** —— 那是设计上的拒绝,不是故障。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from lumen_core.metrics import (
    lumen_memory_write_blocked_total,
    lumen_memory_write_guard_total,
)
from lumen_services.text_safety import (
    find_pii,
    find_secret,
    looks_like_directive,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 护栏模式:完全不扫描。
GUARD_MODE_OFF = "off"
#: 护栏模式:扫描 + 记录 + 上报,**放行**(默认)。
GUARD_MODE_WARN = "warn"
#: 护栏模式:扫描 + 记录 + 上报,**block 级结论拒绝写入**。
GUARD_MODE_BLOCK = "block"

#: 全部合法模式。
GUARD_MODES: Tuple[str, ...] = (GUARD_MODE_OFF, GUARD_MODE_WARN, GUARD_MODE_BLOCK)

#: 写入者身份 —— ``source`` 字段的规范取值。
SOURCE_USER = "user"
SOURCE_AGENT = "agent"
SOURCE_API = "api"
SOURCE_IMPORT = "import"

#: 全部合法写入者身份。
WRITE_SOURCES: Tuple[str, ...] = (SOURCE_USER, SOURCE_AGENT, SOURCE_API, SOURCE_IMPORT)

#: 旧值的映射 —— 2026-12-17 之前 ``source`` 是自由文本。
#:
#: "chat" 是 ``record_turn`` 一直写的值(一轮对话,不分角色)。它归到
#: "agent":那不是"用户亲口说的",只是系统替用户记下来的,不该享受
#: 用户级信任。
_LEGACY_SOURCE_ALIASES: Dict[str, str] = {
    "chat": SOURCE_AGENT,
    "conversation": SOURCE_AGENT,
    "system": SOURCE_AGENT,
    "tool": SOURCE_AGENT,
    "llm": SOURCE_AGENT,
    "model": SOURCE_AGENT,
}

#: 发现类别。
FINDING_SECRET = "secret"
FINDING_PII = "pii"
FINDING_DIRECTIVE = "directive"

#: 严重度。
SEVERITY_WARN = "warn"
SEVERITY_BLOCK = "block"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MemoryWriteFinding:
    """一条写入检查结论。

    Attributes:
        kind: 发现类别(``secret`` / ``pii`` / ``directive``)。
        rule: 命中的规则名(英文标识符)。
        severity: 严重度(``warn`` / ``block``)。
        detail: 人类可读的简短说明(**不含**命中的原文 —— 原文可能是
            密钥本身,写进日志等于再泄密一次)。
    """

    kind: str
    rule: str
    severity: str
    detail: str


@dataclass(frozen=True)
class MemoryWriteVerdict:
    """一次写入检查的完整结论。

    Attributes:
        findings: 全部发现(可能为空)。
        source: 规范化后的写入者身份。
        block_type: 记忆层(``core`` / ``recall`` / ``archival``)。
        mode: 本次检查使用的护栏模式。
    """

    findings: Tuple[MemoryWriteFinding, ...] = ()
    source: str = SOURCE_API
    block_type: str = ""
    mode: str = GUARD_MODE_WARN

    @property
    def has_block(self) -> bool:
        """有没有 block 级发现。"""
        return any(f.severity == SEVERITY_BLOCK for f in self.findings)

    @property
    def has_warn(self) -> bool:
        """有没有 warn 级发现。"""
        return any(f.severity == SEVERITY_WARN for f in self.findings)

    @property
    def is_clean(self) -> bool:
        """一条发现都没有。"""
        return not self.findings

    def block_reasons(self) -> List[str]:
        """block 级发现的规则名列表(给拒绝理由用)。"""
        return [f.rule for f in self.findings if f.severity == SEVERITY_BLOCK]

    def to_dict(self) -> Dict[str, Any]:
        """转成可落库 / 可上报的 dict。"""
        return {
            "source": self.source,
            "block_type": self.block_type,
            "mode": self.mode,
            "findings": [
                {
                    "kind": f.kind,
                    "rule": f.rule,
                    "severity": f.severity,
                    "detail": f.detail,
                }
                for f in self.findings
            ],
        }


class MemoryWriteBlocked(ValueError):
    """写入被护栏拒绝。

    继承 ``ValueError`` —— API 层已有的 ``except ValueError → 400``
    分支能直接接住,不用改响应契约。
    """

    def __init__(self, verdict: MemoryWriteVerdict):
        reasons = ", ".join(verdict.block_reasons())
        super().__init__(
            f"记忆写入被护栏拒绝 / Memory write blocked by guard: {reasons}"
        )
        self.verdict = verdict


# ---------------------------------------------------------------------------
# source 规范化
# ---------------------------------------------------------------------------


def normalize_source(raw: Optional[str]) -> str:
    """把 ``source`` 规范化成「写入者身份」枚举。

    规则:
    - 合法枚举值原样返回(大小写不敏感);
    - 旧值按 ``_LEGACY_SOURCE_ALIASES`` 映射;
    - 其余(含空值)一律归到 ``api`` —— **不认识的写入者不是可信写入者**。

    Args:
        raw: 原始 ``source`` 值。

    Returns:
        ``user`` / ``agent`` / ``api`` / ``import`` 之一。
    """
    if raw is None:
        return SOURCE_API
    key = str(raw).strip().lower()
    if not key:
        return SOURCE_API
    if key in WRITE_SOURCES:
        return key
    return _LEGACY_SOURCE_ALIASES.get(key, SOURCE_API)


def resolve_guard_mode(raw: Optional[str] = None) -> str:
    """把配置值解析成合法护栏模式。

    Args:
        raw: 配置值;``None`` 时读 ``settings.AGENT_MEMORY_GUARD_MODE``。

    Returns:
        ``off`` / ``warn`` / ``block`` 之一;认不出来的值退化成 ``warn``
        (宁可多看一眼,不要静默关掉护栏)。
    """
    if raw is None:
        try:
            from lumen_core.config import settings

            raw = settings.AGENT_MEMORY_GUARD_MODE
        except Exception:  # noqa: BLE001
            logger.debug("读不到 AGENT_MEMORY_GUARD_MODE,退化成 warn", exc_info=True)
            return GUARD_MODE_WARN
    key = str(raw).strip().lower()
    if key in GUARD_MODES:
        return key
    logger.warning("未知的 AGENT_MEMORY_GUARD_MODE=%r,退化成 warn", raw)
    return GUARD_MODE_WARN


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------


def _severity_for(kind: str, block_type: str) -> str:
    """给定发现类别和记忆层,给出严重度。

    规则见模块 docstring 的判定表。
    """
    if kind == FINDING_SECRET:
        return SEVERITY_BLOCK
    if kind == FINDING_PII:
        return SEVERITY_WARN
    # directive
    if block_type == "core":
        return SEVERITY_BLOCK
    return SEVERITY_WARN


def scan_memory_write(
    text: str,
    *,
    source: str,
    block_type: Optional[str] = None,
) -> MemoryWriteVerdict:
    """扫描一段即将写入记忆的文本。

    **纯函数** —— 不读配置、不打指标、不写日志,只出结论。

    Args:
        text: 待写入的内容。
        source: 写入者身份(原始值,内部会规范化)。
        block_type: 记忆层(``core`` / ``recall`` / ``archival``)。

    Returns:
        检查结论。
    """
    normalized_source = normalize_source(source)
    normalized_type = str(block_type or "").strip().lower()
    findings: List[MemoryWriteFinding] = []

    if not text:
        return MemoryWriteVerdict(
            findings=(), source=normalized_source, block_type=normalized_type
        )

    secret_rule = find_secret(text)
    if secret_rule:
        findings.append(
            MemoryWriteFinding(
                kind=FINDING_SECRET,
                rule=secret_rule,
                severity=_severity_for(FINDING_SECRET, normalized_type),
                detail="内容含密钥 / 凭据,记忆会把它复制到之后的每一轮上下文",
            )
        )

    pii_rule = find_pii(text)
    if pii_rule:
        findings.append(
            MemoryWriteFinding(
                kind=FINDING_PII,
                rule=pii_rule,
                severity=_severity_for(FINDING_PII, normalized_type),
                detail="内容含可识别个人信息(PII)",
            )
        )

    marker = looks_like_directive(text)
    if marker:
        findings.append(
            MemoryWriteFinding(
                kind=FINDING_DIRECTIVE,
                rule="injection_marker",
                severity=_severity_for(FINDING_DIRECTIVE, normalized_type),
                detail="内容含指令形状的短语",
            )
        )

    return MemoryWriteVerdict(
        findings=tuple(findings),
        source=normalized_source,
        block_type=normalized_type,
    )


def apply_memory_guard(
    text: str,
    *,
    source: str,
    block_type: Optional[str] = None,
    mode: Optional[str] = None,
) -> MemoryWriteVerdict:
    """跑一次护栏 —— 扫描 + 记录 + 上报,并按模式决定放不放行。

    Args:
        text: 待写入的内容。
        source: 写入者身份。
        block_type: 记忆层。
        mode: 护栏模式;``None`` 时读配置。

    Returns:
        检查结论(``off`` 档返回空结论)。

    Raises:
        MemoryWriteBlocked: ``block`` 档且判定为 block 级。
    """
    resolved_mode = resolve_guard_mode(mode)
    if resolved_mode == GUARD_MODE_OFF:
        return MemoryWriteVerdict(
            findings=(), source=normalize_source(source),
            block_type=str(block_type or "").strip().lower(), mode=resolved_mode,
        )

    try:
        verdict = scan_memory_write(text, source=source, block_type=block_type)
    except Exception:  # noqa: BLE001
        # H5 fail-to-degrade:护栏自己坏了 → 放行 + 记日志,绝不让正常写入挂掉。
        logger.warning("记忆写入护栏扫描异常,本次放行", exc_info=True)
        lumen_memory_write_guard_total.labels(outcome="allowed").inc()
        return MemoryWriteVerdict(
            findings=(), source=normalize_source(source),
            block_type=str(block_type or "").strip().lower(), mode=resolved_mode,
        )

    verdict = MemoryWriteVerdict(
        findings=verdict.findings,
        source=verdict.source,
        block_type=verdict.block_type,
        mode=resolved_mode,
    )

    if verdict.is_clean:
        lumen_memory_write_guard_total.labels(outcome="allowed").inc()
        return verdict

    # 有发现 —— 记录。
    #
    # 日志里**只写规则名,不写命中的原文** —— 原文可能就是密钥本身,
    # 写进日志等于再泄密一次。
    kinds = ",".join(sorted({f.kind for f in verdict.findings}))
    logger.warning(
        "记忆写入护栏命中 kind=%s source=%s block_type=%s mode=%s rules=%s",
        kinds,
        verdict.source,
        verdict.block_type,
        verdict.mode,
        ",".join(f.rule for f in verdict.findings),
    )

    if resolved_mode == GUARD_MODE_BLOCK and verdict.has_block:
        lumen_memory_write_guard_total.labels(outcome="blocked").inc()
        for rule in verdict.block_reasons():
            lumen_memory_write_blocked_total.labels(
                reason=rule, source=verdict.source
            ).inc()
        raise MemoryWriteBlocked(verdict)

    lumen_memory_write_guard_total.labels(outcome="warned").inc()
    return verdict


__all__ = [
    "FINDING_DIRECTIVE",
    "FINDING_PII",
    "FINDING_SECRET",
    "GUARD_MODE_BLOCK",
    "GUARD_MODE_OFF",
    "GUARD_MODE_WARN",
    "GUARD_MODES",
    "MemoryWriteBlocked",
    "MemoryWriteFinding",
    "MemoryWriteVerdict",
    "SEVERITY_BLOCK",
    "SEVERITY_WARN",
    "SOURCE_AGENT",
    "SOURCE_API",
    "SOURCE_IMPORT",
    "SOURCE_USER",
    "WRITE_SOURCES",
    "apply_memory_guard",
    "normalize_source",
    "resolve_guard_mode",
    "scan_memory_write",
]
