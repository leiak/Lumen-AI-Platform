"""P2-3: 情节记忆(反思缓冲区)—— Reflexion 的 episodic memory。

课程依据(phase 14 lesson 03 —— Reflexion):

- **Actor / Evaluator / Self-Reflector + Episodic memory** —— 一次任务失败后,
  评估器给出信号,自反思器总结出一条教训("我上次栽在这儿,下次该怎么做"),
  存进情节记忆;下一轮**同类任务**开始前,把缓冲区拼进 prompt。

- **TTL 按试次计数,不按墙钟** —— 课程 hard reject:按时间过期无法离线重放。
  每条教训记住"写下时是第几次试次"(``trial_seq``)和"还能活几次试次"
  (``ttl_trials``,默认 10)。当前试次序号由 ``agent_reflection_counters``
  表维护,每跑完一次任务 +1。

- **scope 政策** —— 三个作用域:task_class(默认,同类任务共享)/ user
  (只放用户特有偏好)/ agent(跨所有用户)。课程 hard reject:**不得自动
  升级到 agent 作用域** —— 所以 ``ReflectionScope.WRITABLE`` 里没有它,
  写到 agent 作用域会被直接拒掉。

- **去重** —— 完全相同的教训折叠成一条;近似的(词项余弦 > 0.9 或最长
  公共子串 ≥ 80%)**只留最新的一条**(旧的置失效,行留着可审计)。

- **prompt 集成** —— 输出一段 "What I learned from prior trials",
  最多 6 条;超出的折叠成一条摘要项。

- **外部故障不反思** —— 网络抖动 / 上游 500 这类失败跟 agent 的行为
  无关,反思它只会往缓冲区里灌垃圾。

判定全是**确定性**的(lesson 38:判定与执行分离)—— 本模块不调 LLM。
反思**文本**的生成在调用方(默认走确定性模板,可选走 LLM 自反思器),
这里只负责"这条反思能不能进缓冲区"。

刻意不做的事:

- 不引 embedding 依赖。近似去重用词项余弦 + 最长公共子串,确定性、
  零依赖 —— 和 P2-1 记忆检索层"不引分词器依赖"的取舍一致。
- 不自动压缩(compaction)。课程要求压缩走 sleep-time、离线跑;
  v1 只提供"超出预算"的判定,压缩留给后续(P2-4 / sleep-time)。
"""

from __future__ import annotations

import difflib
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
    cast,
)

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from lumen_models.reflection import (
    AgentReflection,
    AgentReflectionCounter,
    FailureKind,
    ReflectionScope,
)
from lumen_services.memory_blocks import tokenize

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 教训默认能活多少次试次(课程建议值 10)。
DEFAULT_TTL_TRIALS = 10

#: prompt 里最多展开几条教训(课程建议值 6)。
DEFAULT_PROMPT_ITEMS = 6

#: 单条教训的字符上限 —— 超了截断。
MAX_REFLECTION_CHARS = 500

#: 教训太短就不可能有可执行的下一步动作 —— 低于这个长度直接拒。
MIN_REFLECTION_CHARS = 12

#: "下次要做什么"那一段的最短长度 —— 太短就是空话。
MIN_NEXT_STEP_CHARS = 6

#: 注入 prompt 的那段教训的抬头。
LESSON_HEADER = "【以往教训】"

#: 近似重复的判定阈值(课程:cosine > 0.9 或共享子串 ≥ 80%)。
NEAR_DUPLICATE_THRESHOLD = 0.9

#: 读取生效教训时最多扫多少行(热路径保护)。
#:
#: 一个作用域理论上能攒下成千上万行(每行一次失败)。按 ``trial_seq DESC``
#: 排序取最新 N 行就够了 —— 活得久的教训必然是最新写入的那批。
ACTIVE_SCAN_LIMIT = 500

#: 失败类型 → 中文标签(压缩摘要里用)。
FAILURE_KIND_LABELS: Dict[str, str] = {
    FailureKind.TOOL_ERROR: "工具报错",
    FailureKind.VERIFICATION_FAILED: "校验未通过",
    FailureKind.BUDGET_EXHAUSTED: "轮次耗尽",
    FailureKind.NO_PROGRESS: "无进展",
    FailureKind.LLM_ERROR: "模型报错",
}


# ---------------------------------------------------------------------------
# 确定性质量门
# ---------------------------------------------------------------------------

#: 密钥 / 凭据类模式 —— 命中就拒收这条教训。
_SECRET_PATTERNS: Tuple[re.Pattern, ...] = (
    # OpenAI / Anthropic 风格的 key
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"),
    # AWS access key id
    re.compile(r"AKIA[0-9A-Z]{16}"),
    # GitHub token
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    # JWT
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"),
    # 私钥块
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # key = value 形式
    re.compile(
        r"(?i)\b(password|passwd|pwd|secret|token|api[_\-]?key|access[_\-]?key)\b"
        r"\s*[:=]\s*\S{6,}"
    ),
    # Authorization 头
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9_\-.~+/]{16,}"),
)

#: PII 模式 —— 课程把 PII 跟密钥一起归到 "contains secret" 那一类。
_PII_PATTERNS: Tuple[re.Pattern, ...] = (
    # 中国大陆身份证号
    re.compile(r"\b\d{17}[\dXx]\b"),
    # 中国大陆手机号
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    # 邮箱
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
)

#: 外部故障特征 —— 跟 agent 自身行为无关,不可复现,不该反思。
_EXTERNAL_FAILURE_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"(?i)\btimed?\s*out\b|\btimeout\b|超时"),
    re.compile(
        r"(?i)\bconnection\s+(reset|refused|aborted|error)\b|连接(被重置|失败|中断)"
    ),
    re.compile(r"(?i)\beconnrefused\b|\benotfound\b|\bsocket hang ?up\b|\bdns\b"),
    re.compile(r"(?i)\bnetwork\b|网络(错误|异常|不可用)"),
    re.compile(r"(?i)\bupstream\b|\bbad gateway\b|\bservice unavailable\b"),
    re.compile(r"\b50[0-4]\b"),
    re.compile(r"(?i)\brate limit|\btoo many requests\b|限流|\b429\b"),
)

#: 因果标记 —— 教训必须说清"为什么失败",不然就是空话。
_CAUSE_MARKERS: Tuple[str, ...] = (
    "因为",
    "由于",
    "原因",
    "是因为",
    "because",
    "due to",
    "the reason",
)

#: 下次动作标记 —— 教训必须给出"下次怎么做"。
_NEXT_MARKERS: Tuple[str, ...] = (
    "下次",
    "以后",
    "接下来",
    "下一次",
    "今后",
    "改为",
    "改成",
    "改用",
    "next time",
    "going forward",
    "instead",
)

#: 空泛短语 —— 只有这类内容 = 不可执行。
_VAGUE_MARKERS: Tuple[str, ...] = (
    "更仔细",
    "仔细一点",
    "认真一点",
    "注意一点",
    "小心一点",
    "小心点",
    "再努力",
    "多练习",
    "be more careful",
    "try harder",
    "do better",
    "be careful",
)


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
    for pattern in _SECRET_PATTERNS + _PII_PATTERNS:
        if pattern.search(lowered) or pattern.search(text):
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
    for pattern in _SECRET_PATTERNS + _PII_PATTERNS:
        out = pattern.sub("[已脱敏]", out)
    return out


def has_cause_marker(text: str) -> bool:
    """文本里有没有"因为 / 由于 / 原因是"这类**因果标记**。

    教训必须说清"为什么失败" —— 没有因果就没有可复现的教训。
    """
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _CAUSE_MARKERS)


def find_next_marker_index(text: str) -> int:
    """"下次 / 以后 / 改为 …"这类**下次动作标记**的最早位置;没有返回 -1。"""
    lowered = (text or "").lower()
    best = -1
    for marker in _NEXT_MARKERS:
        idx = lowered.find(marker)
        if idx >= 0 and (best < 0 or idx < best):
            best = idx
    return best


def has_next_action(text: str) -> bool:
    """文本里有没有"下次怎么做"的动作标记(且那一段不太短)。

    "下次"三个字本身不算 —— 后面得跟一个能执行的动作
    (长度 ≥ ``MIN_NEXT_STEP_CHARS``)。
    """
    stripped = (text or "").strip()
    idx = find_next_marker_index(stripped)
    if idx < 0:
        return False
    return len(stripped[idx:]) >= MIN_NEXT_STEP_CHARS


def is_vague_only(text: str) -> bool:
    """是不是**只有空泛话**(命中空泛词、又没有具体动作)。

    课程 hard reject 的典型样本:"be more careful next time"。
    """
    lowered = (text or "").lower()
    if not any(marker in lowered for marker in _VAGUE_MARKERS):
        return False
    concrete = [
        m
        for m in _NEXT_MARKERS
        if m not in ("下次", "以后", "接下来", "下一次", "今后")
    ]
    return not any(m in lowered for m in concrete)


def is_actionable(text: str) -> bool:
    """这条教训是不是**可执行**的。

    课程 hard reject:"be more careful next time" 不是可执行的动作 ——
    重跑自反思器时要强制它给出具体的下一步指令。这里做同样的判定,
    但**不调 LLM**(lesson 38:判定与执行分离)。

    判定条件(全都要满足):

    1. 长度 ≥ ``MIN_REFLECTION_CHARS``;
    2. 含因果标记(说清了为什么失败);
    3. 含下次动作标记(说清了下次怎么做);
    4. 下次动作那一段长度 ≥ ``MIN_NEXT_STEP_CHARS``(不是"下次小心点"这种);
    5. 不是纯空泛短语。

    Args:
        text: 教训正文。

    Returns:
        True = 可执行,允许进缓冲区。
    """
    if not text:
        return False
    stripped = text.strip()
    if len(stripped) < MIN_REFLECTION_CHARS:
        return False

    if not has_cause_marker(stripped):
        return False
    if not has_next_action(stripped):
        return False
    if is_vague_only(stripped):
        return False
    return True


def is_external_failure(failure_kind: str, error_text: str = "") -> bool:
    """这次失败是不是**外部故障**(网络 / 上游 5xx / 限流)。

    课程:外部失败要**丢弃**反思 —— 除非可复现。这类失败跟 agent
    自己的行为没关系,反思它只会往缓冲区灌垃圾(而且换个网络环境就
    完全不适用)。

    Args:
        failure_kind: 失败类型,见 ``FailureKind``。
        error_text: 错误原文。

    Returns:
        True = 外部故障,不该反思。
    """
    # 这两类失败跟外部环境无关,永远可以反思。
    if failure_kind in (
        FailureKind.VERIFICATION_FAILED,
        FailureKind.BUDGET_EXHAUSTED,
        FailureKind.NO_PROGRESS,
    ):
        return False
    if not error_text:
        return False
    lowered = error_text.lower()
    for pattern in _EXTERNAL_FAILURE_PATTERNS:
        if pattern.search(lowered) or pattern.search(error_text):
            return True
    return False


def text_similarity(left: str, right: str) -> float:
    """两条文本的相似度(0..1)。

    取两种度量里较大的那个:

    - **词项余弦** —— 二值词项向量的余弦。中文按二元组切,拉丁按词切
      (复用 ``memory_blocks.tokenize``,不引分词器依赖)。
    - **最长公共子串占比** —— 最长公共子串长度 / 较短文本长度。

    课程判据是"> 0.9 cosine 或共享子串 ≥ 80%",这里用同样的两个口径。

    Args:
        left: 文本 A。
        right: 文本 B。

    Returns:
        0..1 的相似度。
    """
    a = (left or "").strip()
    b = (right or "").strip()
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    tokens_a = set(tokenize(a))
    tokens_b = set(tokenize(b))
    if not tokens_a or not tokens_b:
        return 0.0

    shared = tokens_a & tokens_b
    cosine = len(shared) / ((len(tokens_a) ** 0.5) * (len(tokens_b) ** 0.5))
    if cosine >= NEAR_DUPLICATE_THRESHOLD:
        return cosine

    # 词项重合太低的两条文本,不可能共享 80% 的子串 —— 直接省掉
    # difflib 的 O(n*m) 计算(缓冲区一几十条,全量跑不划算)。
    overlap = len(shared) / min(len(tokens_a), len(tokens_b))
    if overlap < 0.5:
        return cosine

    # 短文本被长文本完整包含 —— 共享子串 = 短文本本身。
    if a in b or b in a:
        return 1.0

    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    match = matcher.find_longest_match(0, len(a), 0, len(b))
    substring_ratio = match.size / min(len(a), len(b))

    return max(cosine, substring_ratio)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class FailureSignal:
    """一次失败的信号 —— 反思生成的输入。

    Attributes:
        kind: 失败类型,见 ``FailureKind``。
        tool_name: 出问题的工具名。
        error: 错误原文(可能含敏感信息,生成器会脱敏)。
        violations: 校验不通过的具体条目。
        tool_rounds: 已经用掉的工具轮次。
        detail: 其它补充说明。
    """

    kind: str
    tool_name: Optional[str] = None
    error: Optional[str] = None
    violations: List[str] = field(default_factory=list)
    tool_rounds: Optional[int] = None
    detail: Optional[str] = None


@dataclass
class ReflectionRecord:
    """一条教训的只读视图。"""

    id: int
    scope: str
    scope_key: str
    task_class: str
    trial_id: Optional[str]
    trial_seq: int
    ttl_trials: int
    content: str
    failure_kind: str
    evaluator_score: Optional[float]
    created_at: Optional[datetime]

    @classmethod
    def from_row(cls, row: AgentReflection) -> "ReflectionRecord":
        """从 ORM 行构造视图。

        显式 ``cast`` —— SQLAlchemy 声明式把列标成 ``Column[str]``,
        但实例上取到的是真正的 Python 值。
        """
        return cls(
            id=cast(int, row.id),
            scope=cast(str, row.scope),
            scope_key=cast(str, row.scope_key),
            task_class=cast(str, row.task_class),
            trial_id=cast(Optional[str], row.trial_id),
            trial_seq=cast(int, row.trial_seq),
            ttl_trials=cast(int, row.ttl_trials),
            content=cast(str, row.content),
            failure_kind=cast(str, row.failure_kind),
            evaluator_score=cast(Optional[float], row.evaluator_score),
            created_at=cast(Optional[datetime], row.created_at),
        )

    @property
    def trials_left(self) -> int:
        """还剩多少次试次就过期(按当前试次算;没给当前试次时按写下的算)。"""
        return max(0, self.ttl_trials)


@dataclass
class CaptureResult:
    """一次反思捕获的结果。

    Attributes:
        accepted: 是否进了缓冲区。
        reason: 机器可读的原因码(见 ``CaptureReason``)。
        record: 进缓冲区时的教训视图;被拒时是 None。
        superseded_id: 因近似重复而被置失效的旧教训 id。
        message: 人可读的中文说明。
    """

    accepted: bool
    reason: str
    record: Optional[ReflectionRecord] = None
    superseded_id: Optional[int] = None
    message: str = ""


class CaptureReason:
    """捕获结果的因码。"""

    OK = "ok"
    EMPTY = "empty"
    NOT_ACTIONABLE = "not_actionable"
    CONTAINS_SECRET = "contains_secret"
    EXTERNAL_FAILURE = "external_failure"
    DUPLICATE = "duplicate"
    SCOPE_NOT_ALLOWED = "scope_not_allowed"
    NOT_USER_SPECIFIC = "not_user_specific"
    #: 这一回合压根没失败 —— 没有可反思的东西。
    NO_FAILURE = "no_failure"


# ---------------------------------------------------------------------------
# 任务类
# ---------------------------------------------------------------------------


def resolve_task_class(
    *,
    agent_id: Optional[int] = None,
    explicit: Optional[str] = None,
) -> Optional[str]:
    """算出本轮属于哪个任务类。

    任务类是"同类任务"的判据 —— 反思只对同类任务才有意义。

    优先级:

    1. **显式指定**(请求里带的 ``task_class``)—— 调用方最清楚自己
       在做哪一类活(比如"周报生成""工单处理"),直接用它;
    2. **按 agent 兜底** —— 一个 agent 承接的任务就是一类任务,用
       ``agent:<agent_id>`` 当任务类名。

    课程里的三个作用域:

    - ``task_class``(默认)—— 同类任务共享教训;
    - ``user`` —— 只放用户特有偏好;
    - ``agent`` —— 跨所有用户,**不自动升级**。

    Args:
        agent_id: 本轮绑定的智能体 id。
        explicit: 显式指定的任务类名。

    Returns:
        任务类名;既没有 agent 也没有显式指定时返回 None。
    """
    if explicit and explicit.strip():
        return explicit.strip()[:128]
    if agent_id is not None:
        return f"agent:{agent_id}"
    return None


#: 用户特有偏好的标记 —— 只有提到这些的教训才允许升级到 user 作用域。
_USER_SPECIFIC_MARKERS: Tuple[str, ...] = (
    "用户",
    "偏好",
    "习惯",
    "要求",
    "喜欢",
    "不喜欢",
    "preference",
    "user wants",
)


def is_user_specific(text: str) -> bool:
    """这条教训是不是"用户特有偏好"。

    课程 scope 政策:只有当反思说的是**用户特有偏好**时,才允许升级到
    user 作用域。判据必须是确定性的 —— 这里用"提到了用户/偏好"这类
    显式标记。

    Args:
        text: 教训正文。

    Returns:
        True = 看起来是用户特有的。
    """
    if not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in _USER_SPECIFIC_MARKERS)


# ---------------------------------------------------------------------------
# 确定性反思生成
# ---------------------------------------------------------------------------

#: 错误原文在教训里最多保留多少字符。
_MAX_ERROR_CHARS = 120


def _snippet(text: Optional[str], limit: int = _MAX_ERROR_CHARS) -> str:
    """截短并脱敏一段错误原文。"""
    if not text:
        return ""
    cleaned = redact_secrets(str(text)).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "…"
    return cleaned


def build_reflection(signal: FailureSignal) -> str:
    """按失败信号生成一条**确定性**教训。

    课程里的形状是 "I failed to do X because Y; next time, Z." —— 这里
    照着生成,并且保证三要素齐全:做了什么、为什么失败、下次怎么做。

    不调 LLM:这条路是**兜底**,保证反思零延迟、零成本、行为确定。
    想要更贴合上下文的措辞,走可选的 LLM 自反思器(见 P2-3c)。

    Args:
        signal: 失败信号。

    Returns:
        教训正文(空串表示这个信号生成不出教训)。
    """
    kind = signal.kind
    tool = _snippet(signal.tool_name, 60)
    error = _snippet(signal.error)

    if kind == FailureKind.TOOL_ERROR:
        cause = (
            f"调用工具 {tool} 时报错({error})"
            if tool and error
            else (f"调用工具 {tool} 时报错" if tool else f"工具调用报错({error})")
        )
        return (
            f"本次任务没能完成,因为{cause};"
            "下次调用工具前先核对参数名和必填字段,并先读一遍报错信息再重试。"
        )

    if kind == FailureKind.VERIFICATION_FAILED:
        detail = "、".join(_snippet(v, 60) for v in signal.violations[:3])
        cause = (
            f"工具 {tool} 的返回结果没有通过接地校验({detail})"
            if detail
            else f"工具 {tool} 的返回结果没有通过接地校验"
        )
        return (
            f"本次任务没能完成,因为{cause};"
            "下次要让工具真正完成目标操作,并在采纳结果前核对里面确实有目标数据。"
        )

    if kind == FailureKind.BUDGET_EXHAUSTED:
        rounds = (
            f"用掉 {signal.tool_rounds} 个工具轮次"
            if signal.tool_rounds
            else "用完工具轮次"
        )
        return (
            f"本次任务没能完成,因为{rounds}预算还没给出最终答案就停了;"
            "下次先规划好要几步、每步做什么,并在轮次用完前先给出阶段性结论。"
        )

    if kind == FailureKind.NO_PROGRESS:
        cause = (
            f"工具 {tool} 连续多轮调用没有带来任何新进展"
            if tool
            else "连续多轮工具调用没有带来任何新进展"
        )
        return (
            f"本次任务没能完成,因为{cause};"
            "下次换一条路径(换工具、缩小范围,或先向用户澄清),不要重复同样的调用。"
        )

    if kind == FailureKind.LLM_ERROR:
        cause = f"模型调用失败({error})" if error else "模型调用失败"
        return (
            f"本次任务没能完成,因为{cause};"
            "下次遇到同样输入时先确认上下文长度和参数,必要时缩短上下文再重试。"
        )

    return ""


# ---------------------------------------------------------------------------
# 纯函数:反思决策(不碰 DB)
# ---------------------------------------------------------------------------

#: 拒绝原因码 → 人可读说明(写路径和离线评测共用一份)。
_REJECTION_MESSAGES: Dict[str, str] = {
    CaptureReason.EMPTY: "教训内容为空",
    CaptureReason.CONTAINS_SECRET: "教训里含密钥 / 凭据 / PII,已拒收(未落库)",
    CaptureReason.NOT_ACTIONABLE: "教训不可执行(缺因果或缺具体下一步动作),已拒收",
    CaptureReason.NOT_USER_SPECIFIC: "只有用户特有偏好才允许写到 user 作用域",
}


def check_reflection_content(
    text: str,
    *,
    scope: str = ReflectionScope.TASK_CLASS,
    secret_source: Optional[str] = None,
) -> Optional[str]:
    """反思内容的确定性质量门 —— **纯函数**,不碰 DB,可离线评测。

    判定顺序跟写路径一致(空 → 密钥 → 可执行 → 用户特有)。全部是确定性
    检查,**不调 LLM**(lesson 38:判定与执行分离)。

    Args:
        text: 教训正文(会被 strip)。
        scope: 目标作用域 —— ``user`` 作用域额外要求"用户特有偏好"。
        secret_source: 另行扫描密钥的原文;默认扫 ``text`` 自身。写路径
            会把**截断前**的原文传进来 —— 截断可能把密钥切成半截,让它
            躲过模式匹配。

    Returns:
        None = 通过;否则返回拒绝原因码(``CaptureReason`` 常量)。
    """
    body = (text or "").strip()
    if not body:
        return CaptureReason.EMPTY
    scan = secret_source if secret_source is not None else body
    if contains_secret(scan or ""):
        return CaptureReason.CONTAINS_SECRET
    if not is_actionable(body):
        return CaptureReason.NOT_ACTIONABLE
    if scope == ReflectionScope.USER and not is_user_specific(body):
        return CaptureReason.NOT_USER_SPECIFIC
    return None


@dataclass(frozen=True)
class ReflectionDecision:
    """一次反思的**纯函数**结论(不落库)。

    Attributes:
        accepted: 是否通过全部质量门。
        reason: 原因码(见 ``CaptureReason``)。
        content: 通过时的教训正文(已截断到 ``MAX_REFLECTION_CHARS``)。
        failure_kind: 这次失败的类型。
        message: 人可读的中文说明。
    """

    accepted: bool
    reason: str
    content: str = ""
    failure_kind: str = ""
    message: str = ""


def evaluate_reflection(
    signal: FailureSignal,
    *,
    content: Optional[str] = None,
    scope: str = ReflectionScope.TASK_CLASS,
) -> ReflectionDecision:
    """失败信号 → 反思结论(**纯函数**,不碰 DB)。

    这是反思策略的**唯一真相源** —— 运行时写路径(``capture_run_failure``)
    和 P2-3c 的离线评测(``lumen_services.eval.reflection_metrics``)都调它。
    策略改了,评测立刻跟着变 —— 不会出现"评测的是一套策略、线上跑的是
    另一套"。

    流程:

    1. 外部故障(网络 / 上游 5xx / 限流)→ 直接拒(课程 hard reject);
    2. 生成正文:默认走确定性模板;``content`` 非空时用它(LLM 自反思器
       的输出);
    3. 过内容质量门(``check_reflection_content``);
    4. LLM 自反思器的输出没过门 → **回退**到确定性模板再试一次。

    Args:
        signal: 失败信号。
        content: 已生成好的正文;不给就用确定性模板生成。
        scope: 目标作用域。

    Returns:
        ``ReflectionDecision``。
    """
    if is_external_failure(signal.kind, signal.error or ""):
        return ReflectionDecision(
            accepted=False,
            reason=CaptureReason.EXTERNAL_FAILURE,
            failure_kind=signal.kind,
            message="外部故障(网络 / 上游报错),按课程要求不反思",
        )

    generated = content if content is not None else build_reflection(signal)
    decision = _gate(generated, scope=scope, failure_kind=signal.kind)
    if not decision.accepted and content is not None:
        # 自反思器的输出没过门 → 回退到确定性模板(它是兜底,必须能用)。
        decision = _gate(
            build_reflection(signal), scope=scope, failure_kind=signal.kind
        )
        if decision.accepted:
            decision = ReflectionDecision(
                accepted=True,
                reason=CaptureReason.OK,
                content=decision.content,
                failure_kind=decision.failure_kind,
                message="自反思输出未通过质量门,已回退到确定性模板",
            )
    return decision


def _gate(
    text: str,
    *,
    scope: str,
    failure_kind: str = "",
) -> ReflectionDecision:
    """正文 → 质量门结论(截断 → 扫描密钥 → 查可执行性)。"""
    raw = (text or "").strip()
    if not raw:
        return ReflectionDecision(
            accepted=False,
            reason=CaptureReason.EMPTY,
            failure_kind=failure_kind,
            message=_REJECTION_MESSAGES[CaptureReason.EMPTY],
        )
    body = raw[:MAX_REFLECTION_CHARS]
    reason = check_reflection_content(body, scope=scope, secret_source=raw)
    if reason is not None:
        return ReflectionDecision(
            accepted=False,
            reason=reason,
            content=body,
            failure_kind=failure_kind,
            message=_REJECTION_MESSAGES.get(reason, "教训未通过质量门"),
        )
    return ReflectionDecision(
        accepted=True,
        reason=CaptureReason.OK,
        content=body,
        failure_kind=failure_kind,
        message="教训通过质量门",
    )


# ---------------------------------------------------------------------------
# prompt 渲染
# ---------------------------------------------------------------------------


def render_lesson_block(
    records: Sequence[ReflectionRecord],
    max_items: int = DEFAULT_PROMPT_ITEMS,
) -> str:
    """把教训渲染成注入 prompt 的那一段。

    课程要求:输出一段 "What I learned from prior trials",最多 6 条,
    超出折叠成一条摘要项。

    Args:
        records: 教训列表(按试次序号**从新到旧**排)。
        max_items: 最多展开几条。

    Returns:
        渲染好的正文;没有教训时返回空串。
    """
    if not records:
        return ""

    lines: List[str] = []
    for record in records[:max_items]:
        content = (record.content or "").strip()
        if not content:
            continue
        lines.append(f"- [试次 {record.trial_seq}] {content}")

    if not lines:
        return ""

    overflow = len(records) - len(lines)
    if overflow > 0:
        kinds = Counter(r.failure_kind for r in records[len(lines) :])
        summary = "、".join(
            f"{FAILURE_KIND_LABELS.get(kind, kind)} {count} 条"
            for kind, count in kinds.most_common()
        )
        lines.append(f"- (另有 {overflow} 条较早的教训未展开:{summary})")

    return (
        f"{LESSON_HEADER}\n"
        "以下是这个任务类在此前试错中总结的教训,请在本次执行中避开同样的错误:\n\n"
        + "\n".join(lines)
    )


# ---------------------------------------------------------------------------
# 缓冲区
# ---------------------------------------------------------------------------


class ReflectionBuffer:
    """情节记忆缓冲区 —— 教训的写 / 读 / 过期判定。

    Usage:
        buffer = ReflectionBuffer()
        seq = buffer.record_trial(db, tenant_id=1, scope="task_class",
                                  scope_key="agent:3")
        result = buffer.capture(
            db, tenant_id=1, scope="task_class", scope_key="agent:3",
            task_class="agent:3", content=text,
            failure_kind=FailureKind.TOOL_ERROR, trial_seq=seq,
        )
        lessons = buffer.active(db, tenant_id=1, scope="task_class",
                                scope_key="agent:3")
    """

    # -- 写 ---------------------------------------------------------------

    def record_trial(
        self,
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
    ) -> int:
        """记一次试次 —— 作用域内的试次序号 +1,返回新序号。

        TTL 按试次计数,所以**每跑完一次任务**(不论成败)都要记一次。
        课程 hard reject:不能拿墙钟代替试次 —— 墙钟过期没法离线重放。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            scope: 作用域,见 ``ReflectionScope``。
            scope_key: 作用域内的标识。

        Returns:
            新的试次序号;写失败时返回 0。
        """
        if scope not in ReflectionScope.ALL:
            raise ValueError(f"未知 scope {scope!r}")
        key = str(scope_key)
        if not key:
            raise ValueError("scope_key 不能为空")

        row = self._counter_row(db, tenant_id=tenant_id, scope=scope, scope_key=key)
        if row is not None:
            # 用 setattr 而不是 ``row.trial_seq = ...`` —— 声明式模型把列
            # 标成 Column[int],直接赋值在 mypy 看来是类型错误。
            setattr(row, "trial_seq", int(row.trial_seq or 0) + 1)
            db.commit()
            db.refresh(row)
            return int(row.trial_seq)

        try:
            row = AgentReflectionCounter(
                tenant_id=tenant_id,
                scope=scope,
                scope_key=key,
                trial_seq=1,
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return int(row.trial_seq)
        except IntegrityError:
            # 并发下另一个请求先插了 —— 回滚重来一次。
            db.rollback()
            row = self._counter_row(db, tenant_id=tenant_id, scope=scope, scope_key=key)
            if row is None:
                return 0
            setattr(row, "trial_seq", int(row.trial_seq or 0) + 1)
            db.commit()
            db.refresh(row)
            return int(row.trial_seq)

    def capture(
        self,
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
        task_class: str,
        content: str,
        failure_kind: str,
        trial_id: Optional[str] = None,
        trial_seq: Optional[int] = None,
        ttl_trials: int = DEFAULT_TTL_TRIALS,
        evaluator_score: Optional[float] = None,
        agent_id: Optional[int] = None,
        user_id: Optional[int] = None,
    ) -> CaptureResult:
        """把一条教训写进缓冲区(**先过质量门**)。

        质量门按顺序:

        1. scope 必须是可自动写入的(agent 作用域直接拒);
        2. 内容非空;
        3. 不含密钥 / PII;
        4. 可执行(说清了为什么失败 + 下次怎么做);
        5. user 作用域的教训必须真的是用户特有偏好;
        6. 完全重复 → 折叠;近似重复 → 只留最新。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            scope: 作用域,见 ``ReflectionScope``。
            scope_key: 作用域内的标识。
            task_class: 任务类名。
            content: 教训正文。
            failure_kind: 失败类型,见 ``FailureKind``。
            trial_id: 来源试次标识(``agent_runs.run_id``)。
            trial_seq: 写下这条教训时的试次序号;不给就用当前计数。
            ttl_trials: 这条教训能活多少次试次。
            evaluator_score: 评估器分数。
            agent_id: 相关智能体 id。
            user_id: 相关用户 id。

        Returns:
            ``CaptureResult`` —— 带上原因码,调用方据此决定要不要记日志。
        """
        if scope not in ReflectionScope.WRITABLE:
            return CaptureResult(
                accepted=False,
                reason=CaptureReason.SCOPE_NOT_ALLOWED,
                message=(
                    f"作用域 {scope!r} 不允许自动写入 —— 课程 hard reject:"
                    "不得自动升级到 agent 作用域"
                ),
            )

        raw = (content or "").strip()
        if not raw:
            return CaptureResult(
                accepted=False,
                reason=CaptureReason.EMPTY,
                message=_REJECTION_MESSAGES[CaptureReason.EMPTY],
            )
        text = raw[:MAX_REFLECTION_CHARS]

        # 质量门 —— 密钥扫**截断前的原文**(截断可能把密钥切成半截),
        # 其余判定用截断后的正文(跟最终落库的内容一致)。
        reason = check_reflection_content(text, scope=scope, secret_source=raw)
        if reason is not None:
            return CaptureResult(
                accepted=False,
                reason=reason,
                message=_REJECTION_MESSAGES.get(reason, "教训未通过质量门"),
            )

        key = str(scope_key)
        if not key:
            return CaptureResult(
                accepted=False,
                reason=CaptureReason.EMPTY,
                message="scope_key 不能为空",
            )

        existing = self._rows(db, tenant_id=tenant_id, scope=scope, scope_key=key)
        superseded_id: Optional[int] = None
        for row in existing:
            if row.invalidated_at is not None:
                continue  # 已失效的不参与去重
            if (row.content or "").strip() == text:
                return CaptureResult(
                    accepted=False,
                    reason=CaptureReason.DUPLICATE,
                    message="完全相同的教训已存在,折叠为一条",
                )
            if text_similarity(row.content or "", text) >= NEAR_DUPLICATE_THRESHOLD:
                # 近似重复 → 只留最新的一条:旧的置失效(行留着可审计)。
                superseded_id = row.id
                row.invalidated_at = datetime.utcnow()
                row.invalidated_reason = "near_duplicate_superseded"

        seq = trial_seq
        if seq is None:
            seq = self.current_trial_seq(
                db, tenant_id=tenant_id, scope=scope, scope_key=key
            )

        record = AgentReflection(
            tenant_id=tenant_id,
            scope=scope,
            scope_key=key,
            task_class=(task_class or key)[:128],
            agent_id=agent_id,
            user_id=user_id,
            trial_id=trial_id,
            trial_seq=int(seq or 0),
            ttl_trials=max(1, int(ttl_trials)),
            content=text,
            failure_kind=failure_kind,
            evaluator_score=evaluator_score,
        )
        db.add(record)
        db.commit()
        db.refresh(record)
        return CaptureResult(
            accepted=True,
            reason=CaptureReason.OK,
            record=ReflectionRecord.from_row(record),
            superseded_id=superseded_id,
            message="教训已写入情节记忆",
        )

    # -- 读 ---------------------------------------------------------------

    def current_trial_seq(
        self,
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
    ) -> int:
        """作用域当前的试次序号(没有记录过就是 0)。"""
        row = self._counter_row(
            db, tenant_id=tenant_id, scope=scope, scope_key=str(scope_key)
        )
        return int(row.trial_seq or 0) if row is not None else 0

    def active(
        self,
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
        limit: Optional[int] = None,
        current_seq: Optional[int] = None,
    ) -> List[ReflectionRecord]:
        """当前生效的教训(按试次序号从新到旧)。

        过期判定 = ``当前试次 - 写下时的试次 >= ttl_trials`` —— **按试次
        计数,不按墙钟**(课程 hard reject)。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            scope: 作用域。
            scope_key: 作用域标识。
            limit: 最多返回几条。
            current_seq: 当前试次序号;不给就去计数器表查。

        Returns:
        生效的教训列表。
        """
        if scope not in ReflectionScope.ALL:
            raise ValueError(f"未知 scope {scope!r}")
        key = str(scope_key)
        if not key:
            return []

        seq = current_seq
        if seq is None:
            seq = self.current_trial_seq(
                db, tenant_id=tenant_id, scope=scope, scope_key=key
            )

        rows = self._rows(
            db,
            tenant_id=tenant_id,
            scope=scope,
            scope_key=key,
            # 热路径上限 —— 活得久的教训必然是最新写入的那批,取最新
            # ACTIVE_SCAN_LIMIT 行足够覆盖。
            limit=ACTIVE_SCAN_LIMIT,
        )
        alive: List[ReflectionRecord] = []
        for row in rows:
            if row.invalidated_at is not None:
                continue
            age = seq - int(row.trial_seq or 0)
            if age >= int(row.ttl_trials or DEFAULT_TTL_TRIALS):
                continue  # 试次已经用完 → 过期
            alive.append(ReflectionRecord.from_row(row))
        # 从新到旧。
        alive.sort(key=lambda r: (-r.trial_seq, -r.id))
        if limit is not None and limit >= 0:
            alive = alive[:limit]
        return alive

    def stale(
        self,
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
        horizon: int = 2,
        limit: int = 50,
    ) -> List[ReflectionRecord]:
        """快过期的教训报告。

        课程要求输出一份 "stale reflections" 报告,列出马上要过期的条目。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            scope: 作用域。
            scope_key: 作用域标识。
            horizon: "快到期"的阈值(还剩几次试次算快到期)。
            limit: 最多返回几条。

        Returns:
            快过期的教训列表。
        """
        if scope not in ReflectionScope.ALL:
            raise ValueError(f"未知 scope {scope!r}")
        key = str(scope_key)
        if not key:
            return []

        seq = self.current_trial_seq(
            db, tenant_id=tenant_id, scope=scope, scope_key=key
        )
        rows = self._rows(db, tenant_id=tenant_id, scope=scope, scope_key=key)
        out: List[ReflectionRecord] = []
        for row in rows:
            if row.invalidated_at is not None:
                continue
            age = seq - int(row.trial_seq or 0)
            ttl = int(row.ttl_trials or DEFAULT_TTL_TRIALS)
            if age >= ttl:
                continue  # 已经过期
            if ttl - age <= max(1, horizon):
                out.append(ReflectionRecord.from_row(row))
        out.sort(key=lambda r: (-r.trial_seq, -r.id))
        return out[: max(1, limit)]

    # -- 内部 -------------------------------------------------------------

    @staticmethod
    def _counter_row(
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
    ) -> Optional[AgentReflectionCounter]:
        """取某个作用域的计数器行。"""
        stmt = select(AgentReflectionCounter).where(
            AgentReflectionCounter.tenant_id == tenant_id,
            AgentReflectionCounter.scope == scope,
            AgentReflectionCounter.scope_key == str(scope_key),
        )
        return db.execute(stmt).scalars().first()

    @staticmethod
    def _rows(
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
        limit: Optional[int] = None,
    ) -> List[AgentReflection]:
        """取某个作用域的教训行(含已失效的),按试次序号从新到旧。

        Args:
            limit: 最多取几行。**热路径要给上限** —— 一个作用域理论上
                可以攒下成千上万行(每行一次失败),全捞出来既慢又占内存。
                按 ``trial_seq DESC`` 排序,取最新的若干行就够了:活得
                久的教训必然是新写入的那批。
        """
        stmt = (
            select(AgentReflection)
            .where(
                AgentReflection.tenant_id == tenant_id,
                AgentReflection.scope == scope,
                AgentReflection.scope_key == str(scope_key),
            )
            .order_by(AgentReflection.trial_seq.desc(), AgentReflection.id.desc())
        )
        if limit is not None and limit >= 0:
            stmt = stmt.limit(limit)
        return list(db.execute(stmt).scalars().all())


# ---------------------------------------------------------------------------
# 运行时编排 —— 回合结束后把结局变成一条教训
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReflectionSettings:
    """情节记忆的运行时开关(来自 app settings,可 env 覆盖)。"""

    enabled: bool = True
    ttl_trials: int = DEFAULT_TTL_TRIALS
    prompt_items: int = DEFAULT_PROMPT_ITEMS


def reflection_settings() -> ReflectionSettings:
    """读情节记忆的运行时配置。

    配置读不出来就返回默认值 —— 情节记忆是增强,不该因为配置问题
    把聊天搞挂。
    """
    try:
        from lumen_core.config import settings
    except Exception:  # noqa: BLE001
        return ReflectionSettings()
    try:
        return ReflectionSettings(
            enabled=bool(getattr(settings, "AGENT_REFLECTION_ENABLED", True)),
            ttl_trials=int(
                getattr(settings, "AGENT_REFLECTION_TTL_TRIALS", DEFAULT_TTL_TRIALS)
            ),
            prompt_items=int(
                getattr(settings, "AGENT_REFLECTION_PROMPT_ITEMS", DEFAULT_PROMPT_ITEMS)
            ),
        )
    except Exception:  # noqa: BLE001
        return ReflectionSettings()


@dataclass
class RunOutcome:
    """一次 agent 回合的结局 —— 反思的输入。

    由调用方(chat 端点)在回合跑完后填。**只收集事实**,不做判断 ——
    判断留给 ``select_failure_signal``。

    Attributes:
        stop_reason: 停止原因(``model_done`` / ``budget_exhausted`` /
            ``no_progress``),见 ``lumen_services.agent_stop``。
        tool_rounds: 用掉的工具轮次。
        llm_error: 模型调用失败的错误原文(如果有)。
        tool_failures: 工具执行失败的记录,每条含 ``name`` / ``error``。
        verification_failures: 接地校验不通过的记录,每条含 ``name`` /
            ``violations``。
    """

    stop_reason: Optional[str] = None
    tool_rounds: Optional[int] = None
    llm_error: Optional[str] = None
    tool_failures: List[Dict[str, str]] = field(default_factory=list)
    verification_failures: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        """这一回合有没有值得反思的失败。"""
        return bool(
            self.llm_error
            or self.tool_failures
            or self.verification_failures
            or self.stop_reason in ("budget_exhausted", "no_progress")
        )


#: 失败类型的优先级 —— 同一回合里可能同时有多种失败,挑最"根因"的那条。
#:
#: 排序理由:
#:
#: 1. ``llm_error`` —— 模型压根没跑起来,其它失败都是它的下游症状;
#: 2. ``verification_failed`` —— 工具跑了但结果不合格(P1-3 判 fail),
#:    是"做错了",比"没做完"更值得记;
#: 3. ``tool_error`` —— 工具报错,通常改个参数就能好;
#: 4. ``budget_exhausted`` —— 轮次用完了,是"没规划好";
#: 5. ``no_progress`` —— 工具在空转,是"方法不对"。
_FAILURE_PRIORITY: Tuple[str, ...] = (
    FailureKind.LLM_ERROR,
    FailureKind.VERIFICATION_FAILED,
    FailureKind.TOOL_ERROR,
    FailureKind.BUDGET_EXHAUSTED,
    FailureKind.NO_PROGRESS,
)


def select_failure_signal(outcome: RunOutcome) -> Optional[FailureSignal]:
    """从回合结局里挑出**最值得反思**的那个失败。

    挑一条而不是总结一堆 —— 教训太多模型会被淹没(课程要求 prompt 里
    最多 6 条),而且一条根因比五条症状有用。

    Args:
        outcome: 回合结局。

    Returns:
        失败信号;这一回合没失败时返回 None。
    """
    candidates: List[FailureSignal] = []

    if outcome.llm_error:
        candidates.append(
            FailureSignal(kind=FailureKind.LLM_ERROR, error=outcome.llm_error)
        )

    for item in outcome.verification_failures:
        violations = item.get("violations") or []
        candidates.append(
            FailureSignal(
                kind=FailureKind.VERIFICATION_FAILED,
                tool_name=item.get("name") or None,
                violations=[str(v) for v in violations],
                error="; ".join(str(v) for v in violations),
            )
        )

    for item in outcome.tool_failures:
        candidates.append(
            FailureSignal(
                kind=FailureKind.TOOL_ERROR,
                tool_name=item.get("name") or None,
                error=item.get("error") or "",
            )
        )

    if outcome.stop_reason == "budget_exhausted":
        candidates.append(
            FailureSignal(
                kind=FailureKind.BUDGET_EXHAUSTED,
                tool_rounds=outcome.tool_rounds,
            )
        )
    elif outcome.stop_reason == "no_progress":
        candidates.append(
            FailureSignal(
                kind=FailureKind.NO_PROGRESS,
                tool_rounds=outcome.tool_rounds,
            )
        )

    if not candidates:
        return None

    # 按优先级挑;同优先级取第一个(工具失败按发生顺序)。
    for kind in _FAILURE_PRIORITY:
        for signal in candidates:
            if signal.kind == kind:
                return signal
    return candidates[0]


def capture_run_failure(
    db: Session,
    *,
    tenant_id: int,
    task_class: str,
    outcome: RunOutcome,
    trial_id: Optional[str] = None,
    trial_seq: Optional[int] = None,
    ttl_trials: int = DEFAULT_TTL_TRIALS,
    agent_id: Optional[int] = None,
    user_id: Optional[int] = None,
    scope: str = ReflectionScope.TASK_CLASS,
    scope_key: Optional[str] = None,
    reflector: Optional[Callable[[FailureSignal], Optional[str]]] = None,
) -> CaptureResult:
    """回合失败 → 总结一条教训写进情节记忆。

    流程:

    1. 从结局里挑一条根因(``select_failure_signal``);
    2. 用确定性模板(或可选的 LLM 自反思器)生成正文;
    3. 过质量门(外部故障 / 密钥 / 不可执行 → 拒);
    4. 写进缓冲区(``ReflectionBuffer.capture``)。

    质量门判定在纯函数 ``evaluate_reflection`` 里 —— 运行时和离线评测
    共用同一份策略。

    Args:
        db: 数据库会话。
        tenant_id: 租户 id。
        task_class: 任务类名。
        outcome: 回合结局。
        trial_id: 来源试次标识(``agent_runs.run_id``)。
        trial_seq: 写下这条教训时的试次序号。
        ttl_trials: 教训能活多少次试次。
        agent_id: 相关智能体 id。
        user_id: 相关用户 id。
        scope: 写入作用域;默认 task_class(**不自动升级**)。
        scope_key: 作用域标识;默认取 ``task_class``。
        reflector: 可选的 LLM 自反思器 —— 入参是失败信号,返回正文;
            返回空串 / None 就用确定性模板。它输出不合格时会自动回退。

    Returns:
        ``CaptureResult``;没失败时 ``accepted=False`` /
        ``reason=CaptureReason.NO_FAILURE``。
    """
    signal = select_failure_signal(outcome)
    if signal is None:
        return CaptureResult(
            accepted=False,
            reason=CaptureReason.NO_FAILURE,
            message="这一回合没有可反思的失败",
        )

    content: Optional[str] = None
    if reflector is not None:
        try:
            content = reflector(signal)
        except Exception:  # noqa: BLE001
            # 自反思器炸了不能连累主链路 —— 退回确定性模板。
            logger.warning("LLM 自反思器调用失败,退回确定性模板", exc_info=True)
            content = None

    decision = evaluate_reflection(signal, content=content, scope=scope)
    if not decision.accepted:
        return CaptureResult(
            accepted=False,
            reason=decision.reason,
            message=decision.message,
        )

    key = scope_key or task_class
    return ReflectionBuffer().capture(
        db,
        tenant_id=tenant_id,
        scope=scope,
        scope_key=key,
        task_class=task_class,
        content=decision.content,
        failure_kind=signal.kind,
        trial_id=trial_id,
        trial_seq=trial_seq,
        ttl_trials=ttl_trials,
        agent_id=agent_id,
        user_id=user_id,
    )


class RunFailureCollector:
    """收集一个回合里的失败痕迹。

    chat 端点在工具回调里调用 ``record_tool_step``,收尾时调用
    ``build_outcome`` —— 得到的 ``RunOutcome`` 直接喂给
    ``record_run_reflection``。

    刻意做成一个独立的小对象,而不是把逻辑塞在 chat 端点的闭包里:
    这样"什么算失败"的判定可以被单测钉住。
    """

    def __init__(self) -> None:
        self._tool_failures: List[Dict[str, str]] = []
        self._verification_failures: List[Dict[str, Any]] = []
        self._llm_error: Optional[str] = None

    # -- 收集 -------------------------------------------------------------

    def record_tool_step(self, step: Dict[str, Any]) -> None:
        """记一条工具步(``ChatService._execute_tool_call`` 的返回值)。

        工具报错 ≠ 回合失败 —— 模型可能自己纠正过来了,那一轮 LLM 仍是
        好的。这里只**记录**,不判定 —— 判定留给 ``select_failure_signal``
        (它会挑最根因的那条:校验不通过 > 工具报错 > 轮次耗尽 > 空转)。
        """
        if not isinstance(step, dict):
            return
        if step.get("ok") is False:
            self._tool_failures.append(
                {
                    "name": str(step.get("name") or ""),
                    "error": str(step.get("error") or ""),
                }
            )
            return
        verification = step.get("verification") or {}
        if isinstance(verification, dict) and verification.get("verdict") == "fail":
            self._verification_failures.append(
                {
                    "name": str(step.get("name") or ""),
                    "violations": list(verification.get("violations") or []),
                }
            )

    def record_llm_error(self, error: Optional[str]) -> None:
        """记一次模型调用失败。"""
        if error:
            self._llm_error = error

    # -- 汇总 -------------------------------------------------------------

    def build_outcome(
        self,
        *,
        stop_reason: Optional[str] = None,
        tool_rounds: Optional[int] = None,
        llm_error: Optional[str] = None,
    ) -> RunOutcome:
        """汇总成回合结局。"""
        return RunOutcome(
            stop_reason=stop_reason,
            tool_rounds=tool_rounds,
            llm_error=llm_error or self._llm_error,
            tool_failures=list(self._tool_failures),
            verification_failures=list(self._verification_failures),
        )


def record_run_reflection(
    db: Session,
    *,
    tenant_id: int,
    outcome: RunOutcome,
    agent_id: Optional[int] = None,
    user_id: Optional[int] = None,
    task_class: Optional[str] = None,
    trial_id: Optional[str] = None,
    reflector: Optional[Callable[[FailureSignal], Optional[str]]] = None,
) -> Optional[CaptureResult]:
    """回合结束后:记一次试次,并在有失败时总结一条教训。

    这是给运行时(chat 端点)用的一站式入口 —— 调用方只要把回合的
    结局丢进来,剩下的(开关判断 / 任务类解析 / 试次计数 / 教训捕获)
    都在这里。

    Args:
        db: 数据库会话。
        tenant_id: 租户 id。
        outcome: 回合结局。
        agent_id: 本轮绑定的智能体 id(没有显式任务类时用它兜底)。
        user_id: 当前用户 id。
        task_class: 显式指定的任务类名。
        trial_id: 来源试次标识(``agent_runs.run_id``)。
        reflector: 可选的 LLM 自反思器(见 ``capture_run_failure``)。

    Returns:
        捕获结果;开关关掉 / 没有任务类时返回 None。
    """
    cfg = reflection_settings()
    if not cfg.enabled:
        return None

    key = resolve_task_class(agent_id=agent_id, explicit=task_class)
    if not key:
        # 没有任务类 = 没有"同类任务"这个概念 —— 教训无处安放,
        # 也不该乱放(课程 scope 政策)。
        return None

    buffer = ReflectionBuffer()
    seq = buffer.record_trial(
        db,
        tenant_id=tenant_id,
        scope=ReflectionScope.TASK_CLASS,
        scope_key=key,
    )
    return capture_run_failure(
        db,
        tenant_id=tenant_id,
        task_class=key,
        outcome=outcome,
        trial_id=trial_id,
        trial_seq=seq,
        ttl_trials=cfg.ttl_trials,
        agent_id=agent_id,
        user_id=user_id,
        scope=ReflectionScope.TASK_CLASS,
        scope_key=key,
        reflector=reflector,
    )


__all__ = [
    "ACTIVE_SCAN_LIMIT",
    "CaptureReason",
    "CaptureResult",
    "DEFAULT_PROMPT_ITEMS",
    "DEFAULT_TTL_TRIALS",
    "FAILURE_KIND_LABELS",
    "FailureKind",
    "FailureSignal",
    "LESSON_HEADER",
    "MAX_REFLECTION_CHARS",
    "MIN_NEXT_STEP_CHARS",
    "MIN_REFLECTION_CHARS",
    "NEAR_DUPLICATE_THRESHOLD",
    "ReflectionBuffer",
    "ReflectionDecision",
    "ReflectionRecord",
    "ReflectionScope",
    "ReflectionSettings",
    "RunOutcome",
    "RunFailureCollector",
    "build_reflection",
    "capture_run_failure",
    "check_reflection_content",
    "contains_secret",
    "evaluate_reflection",
    "find_next_marker_index",
    "has_cause_marker",
    "has_next_action",
    "is_actionable",
    "is_vague_only",
    "is_external_failure",
    "is_user_specific",
    "redact_secrets",
    "record_run_reflection",
    "reflection_settings",
    "render_lesson_block",
    "resolve_task_class",
    "select_failure_signal",
    "text_similarity",
]
