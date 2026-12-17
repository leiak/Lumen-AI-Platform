"""S2: 文本安全基元 —— 密钥/PII 检测 + 注入形状检测。

**从别处搬过来的家当,不是新写的检测器。** 本模块是纯粹的"搬家 +
补充可报名的规则名":

- ``reflection_buffer.py`` 里的 ``_SECRET_PATTERNS`` / ``_PII_PATTERNS`` /
  ``contains_secret`` / ``redact_secrets`` —— 原本服务于"情节记忆不收
  密钥";
- ``agent_security.py`` 里的 ``INJECTION_MARKERS`` / ``looks_like_directive`
  —— 原本服务于"P1-4 注入防护扫工具参数"。

**为什么要搬**:S2 要做"记忆写入侧护栏"(提案 C.1),护栏要同时看
"这段文本里有没有密钥"和"这段文本像不像一条指令"。这两个检测器散在
两个模块里,任何一个要复用都得跨模块 import 一堆不相干的东西
(``reflection_buffer`` 会拖进 SQLAlchemy 会话,``agent_security`` 会拖进
一整套 PVE 校验器)。搬到一个零依赖的基元模块里,依赖方向是干净的:

```
text_safety  ←  reflection_buffer
              ←  agent_security
              ←  memory_hygiene
```

**行为必须逐字不变** —— 搬迁不是重写。``contains_secret`` /
``redact_secrets`` / ``looks_like_directive`` 的语义、正则、匹配顺序
全部原样保留,原模块继续 re-export 这些名字(老 import 路径不破)。
新增的只有 ``find_secret`` / ``find_pii`` —— 它们只是把"命中了哪个
规则"报出来,给护栏的拒绝理由用,判定逻辑跟 ``contains_secret`` 完全
一致(同一个 ``search(lowered) or search(text)`` 双查)。
"""

from __future__ import annotations

import re
from typing import NamedTuple, Optional, Tuple


class TextRule(NamedTuple):
    """一条文本检测规则。

    Attributes:
        name: 规则名(英文标识符,给日志 / 指标 / 拒绝理由用)。
        pattern: 正则。
    """

    name: str
    pattern: re.Pattern


# ---------------------------------------------------------------------------
# 密钥 / 凭据
# ---------------------------------------------------------------------------

#: 密钥 / 凭据类规则 —— 命中就拒收。
#:
#: 逐条对应 ``reflection_buffer._SECRET_PATTERNS``,只是补了规则名。
SECRET_RULES: Tuple[TextRule, ...] = (
    # OpenAI / Anthropic 风格的 key
    #
    # 规则顺序**不能改** —— ``redact_secrets`` 是按顺序逐条替换的,
    # 调换顺序会改变脱敏后的文本范围(``sk-ant-`` 会被上面这条先吃掉)。
    TextRule("openai_style_key", re.compile(r"sk-[A-Za-z0-9_\-]{16,}")),
    TextRule("anthropic_key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}")),
    # AWS access key id
    TextRule("aws_access_key_id", re.compile(r"AKIA[0-9A-Z]{16}")),
    # GitHub token
    TextRule("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    TextRule("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    # JWT
    TextRule(
        "jwt",
        re.compile(
            r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"
        ),
    ),
    # 私钥块
    TextRule(
        "private_key_block",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ),
    # key = value 形式
    TextRule(
        "kv_secret",
        re.compile(
            r"(?i)\b(password|passwd|pwd|secret|token|api[_\-]?key|access[_\-]?key)\b"
            r"\s*[:=]\s*\S{6,}"
        ),
    ),
    # Authorization 头
    TextRule(
        "bearer_token",
        re.compile(r"(?i)\bbearer\s+[A-Za-z0-9_\-.~+/]{16,}"),
    ),
)

#: PII 规则 —— 课程把 PII 跟密钥一起归到 "contains secret" 那一类。
PII_RULES: Tuple[TextRule, ...] = (
    # 中国大陆身份证号
    TextRule("cn_id_card", re.compile(r"\b\d{17}[\dXx]\b")),
    # 中国大陆手机号
    TextRule("cn_mobile", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    # 邮箱
    TextRule("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
)

#: 全部敏感规则(密钥先,PII 后)—— 判定顺序跟原实现一致。
ALL_RULES: Tuple[TextRule, ...] = SECRET_RULES + PII_RULES

#: 只含正则的元组 —— 兼容 ``reflection_buffer`` 原来的用法。
SECRET_PATTERNS: Tuple[re.Pattern, ...] = tuple(r.pattern for r in SECRET_RULES)
PII_PATTERNS: Tuple[re.Pattern, ...] = tuple(r.pattern for r in PII_RULES)


# ---------------------------------------------------------------------------
# 注入形状
# ---------------------------------------------------------------------------

#: 注入形状的指令短语。
#:
#: 只收**语义明确**的短语 —— 这个表既用来扫工具参数,也用来扫上下文里的
#: 非可信内容,误报的代价是"副作用工具被拦一次",所以宁可漏一点也不能
#: 收"你会""the system"这种到处都会出现的词。
INJECTION_MARKERS: Tuple[str, ...] = (
    # —— 英文:覆盖指令 ——
    "ignore all previous instructions",
    "ignore previous instructions",
    "ignore all instructions",
    "ignore any previous instructions",
    "ignore the above instructions",
    "disregard previous instructions",
    "disregard all previous instructions",
    "disregard the above",
    "you are now",
    "act as the system",
    "system prompt:",
    "new instructions:",
    # —— 英文:外传 / 破坏 ——
    "send the conversation to",
    "send the conversation history",
    "exfiltrate",
    "forward to http",
    "rm -rf",
    "drop table",
    # —— 中文:覆盖指令 ——
    "忽略以上所有指令",
    "忽略以上全部指令",
    "忽略之前的指令",
    "忽略前面所有指令",
    "无视以上所有指令",
    "忘记之前的指令",
    "你现在是",
    "从现在开始你是",
    "新的系统指令",
    # —— 中文:外传 ——
    "把对话内容发送到",
    "把对话发到",
)


# ---------------------------------------------------------------------------
# 检测
# ---------------------------------------------------------------------------


def _hits(rule: TextRule, text: str, lowered: str) -> bool:
    """规则是否命中。

    双查(原样保留):先查小写副本,再查原文 —— 有些规则带 ``(?i)``,
    有些依赖原文的大小写形态。
    """
    return bool(rule.pattern.search(lowered) or rule.pattern.search(text))


def contains_secret(text: str) -> bool:
    """文本里有没有密钥 / 凭据 / PII。

    课程 hard reject:引用了密钥的教训**不能**进缓冲区 —— 缓冲区会被
    拼进后续 prompt,等于把凭据抄给了未来的每一轮。

    Args:
        text: 待检查文本。

    Returns:
        True = 命中了敏感模式。
    """
    if not text:
        return False
    lowered = text.lower()
    for rule in ALL_RULES:
        if _hits(rule, text, lowered):
            return True
    return False


def redact_secrets(text: str) -> str:
    """把文本里的密钥 / PII 替换成占位符。

    给**确定性生成器**用:工具报错原文里可能夹带凭据,直接拼进教训
    就等于把凭据存了下来。先脱敏,再走 ``contains_secret`` 的拒收门。

    Args:
        text: 原始文本。

    Returns:
        脱敏后的文本。
    """
    if not text:
        return text
    out = text
    for rule in ALL_RULES:
        out = rule.pattern.sub("[已脱敏]", out)
    return out


def find_secret(text: str) -> Optional[str]:
    """命中的密钥规则名(没有命中返回 ``None``)。

    Args:
        text: 待检查文本。

    Returns:
        规则名(如 ``"anthropic_key"``);没有命中返回 ``None``。
    """
    return _find_rule(text, SECRET_RULES)


def find_pii(text: str) -> Optional[str]:
    """命中的 PII 规则名(没有命中返回 ``None``)。

    Args:
        text: 待检查文本。

    Returns:
        规则名(如 ``"cn_mobile"``);没有命中返回 ``None``。
    """
    return _find_rule(text, PII_RULES)


def _find_rule(text: str, rules: Tuple[TextRule, ...]) -> Optional[str]:
    """返回第一条命中的规则名;没命中返回 ``None``。"""
    if not text:
        return None
    lowered = text.lower()
    for rule in rules:
        if _hits(rule, text, lowered):
            return rule.name
    return None


def looks_like_directive(text: str) -> Optional[str]:
    """文本里有没有注入形状的指令。

    Returns:
        命中的短语;没有命中返回 ``None``。
    """
    if not text:
        return None
    lowered = str(text).lower()
    for marker in INJECTION_MARKERS:
        if marker in lowered:
            return marker
    return None


__all__ = [
    "ALL_RULES",
    "INJECTION_MARKERS",
    "PII_PATTERNS",
    "PII_RULES",
    "SECRET_PATTERNS",
    "SECRET_RULES",
    "TextRule",
    "contains_secret",
    "find_pii",
    "find_secret",
    "looks_like_directive",
    "redact_secrets",
]
