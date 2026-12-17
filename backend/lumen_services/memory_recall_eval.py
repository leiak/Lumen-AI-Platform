"""S6: 召回质量评测集 —— 指标 = recall@5 / nDCG。

**为什么有这个东西**：spec §5.5 的提案 E(只读 ``memory_search`` 工具)
在「有一组召回质量评测集」之前**不得开工** —— 没有基线数据就无法证明
主动检索比现在的 pull 模式更好。这份评测集就是那个基线。

**它是什么**：一组「语料(记忆块)+ 标注过的查询 + 期望命中的块」，
跑一遍真实的 ``MemoryBlockStore.search()``，算出召回质量指标。

**它不是什么**：

- 不是「记忆检索工具」—— 本模块**只评测,不提供任何检索入口**;
- 不是「线上打分器」—— 它是离线评测,一次跑完出一张表;
- 不是「数据集平台」—— 用例是**代码里的常量**,不是数据库里的行
  (跟 ``EvalDataset`` 那套 RAG 评测是**两码事**,别混用)。

**语料为什么是合成的**：评测集要能在 CI 里跑,就得**自包含**。
真租户的数据每天都在变,昨天的 recall 数字今天就不可复现。合成语料
保证「同一个 commit 永远同一个指标」—— 这样它才能当**回归门禁**用
(改了打分函数 / 改了分词,指标一掉就被 CI 拦住)。

**怎么换成真实数据**：把 ``CORPUS`` / ``CASES`` 换成真租户的块 +
人工标注的查询即可,``run_recall_eval()`` 的代码一行不用改。
``scripts/run_memory_recall_eval.py`` 可以把当前用例导出成 JSON,
供人工审阅 / 标注。

指标定义(``k`` 默认 5):

- ``recall@k``  = ``|retrieved[:k] ∩ expected| / |expected|``
  —— 该召回的召回回来了多少。
- ``nDCG@k``   = ``DCG@k / IDCG@k``,``DCG@k = Σ 1/log2(rank+1)``
  (rank 从 1 起,只对命中的相关块累加) —— **相关块排得够靠前吗**。
  recall@5 只看「在不在前 5 里」,分不出「排第 1」和「排第 5」;
  nDCG 能。

**当前实测(2026-12-18,合成语料 36 块 / 40 条用例)**::

    recall@5 (macro) = 0.9250
    nDCG@5   (macro) = 0.8424
    完全命中         = 37 / 40

**已知的 3 条漏召**(都是**改述型自然语言查询** —— 跟记忆块正文几乎没有
词面重合):``u-order-01``「我上次买了什么」、``u-device-01``「我一般用什么
设备下单」、``u-review-01``「我之前有评价过吗」。

这 3 条**不是语料写坏了**,而是当前打分方式(词项重合系数
``|Q∩C|/|Q|`` + 0.6 权重)的**固有天花板**:查询越自然、词面重合越低,
得分就越接近 0,只能靠 importance / recency 挤进前 5。

**这正是提案 E 的论据所在** —— 主动检索(``memory_search`` 工具)对
「模型知道自己要什么」的查询没有增量,但对「模型不知道自己要什么」的
改述型查询可能有。要验证这一点,下一步是拿真租户的改述型查询做对比
评测(见 ``scripts/run_memory_recall_eval.py`` 的 ``--export`` 标注流程)。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import log2
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from lumen_models.memory_block import (
    AgentMemoryBlock,
    MemoryBlockType,
    MemoryScope,
)
# 显式 import Tenant —— 只 import memory_block 时 ``tenants`` 表不在
# Base.metadata 里,flush 会炸 NoReferencedTableError(FK 解析不到目标表)。
from lumen_models.tenant import Tenant  # noqa: F401
from lumen_services.memory_blocks import MemoryBlockStore

# ---------------------------------------------------------------------------
# 语料
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CorpusBlock:
    """评测语料里的一块记忆。

    Attributes:
        label: 稳定标识 —— 用例通过它引用这块,不依赖数据库自增 id
            (id 会随环境漂移,label 不会)。
        scope: 逻辑作用域名(``agent`` / ``user`` / ``session``),
            落库时映射成 lesson 09 的 scope taxonomy。
        content: 记忆正文 —— 检索打分就是拿它跟 query 算词项重合。
        block_type: ``recall`` / ``archival``。``core`` 不参与检索
            (``search()`` 本身就排除 core),语料里不放。
        importance: 1..10,参与打分(权重 0.2)。
        age_days: 相对「评测基准时刻」的天数 —— 决定 recency(权重 0.2)。
            写死是为了让 recency 也可复现(真实时间会漂)。
    """

    label: str
    scope: str
    content: str
    block_type: str = MemoryBlockType.RECALL
    importance: int = 5
    age_days: float = 0.0


@dataclass(frozen=True)
class EvalCase:
    """一条标注过的评测用例。

    Attributes:
        case_id: 用例 id(报告里用它定位问题)。
        query: 用户查询原文 —— 检索就拿它当 query。
        scope: 逻辑作用域名。
        expected: 期望命中的 ``CorpusBlock.label`` 列表。**可以多于一条**
            —— 「应该召回」往往是一个事实组,不是单条。
        note: 人工标注备注(为什么这条该召回这些)。
    """

    case_id: str
    query: str
    scope: str
    expected: Tuple[str, ...]
    note: str = ""


#: 逻辑作用域名 → lesson 09 的 scope taxonomy。
SCOPE_TAXONOMY: Mapping[str, str] = {
    "agent": MemoryScope.AGENT,
    "user": MemoryScope.USER,
    "session": MemoryScope.SESSION,
}

#: 语料里故意混入的「近义干扰块」—— 它们跟查询共享大量词项,但不是答案。
#: 没有干扰项,recall@5 会虚高:随便召回 5 条都能「中」。
DISTRACTOR_LABELS: Tuple[str, ...] = (
    "u_other_member_city",
    "a_other_store_lead",
    "a_tea_seasonal",
    "s_wants_workshop",
)


CORPUS: Tuple[CorpusBlock, ...] = (
    # ---------------- user 作用域:顾客个人事实 ----------------
    CorpusBlock(
        label="u_name",
        scope="user",
        content="顾客姓名是林晓雨,昵称晓雨,VIP 客户。",
        importance=8,
    ),
    CorpusBlock(
        label="u_store",
        scope="user",
        content="林晓雨常去的门店是杭州西湖区文三路店,门店编号 1024,会员等级金卡。",
        importance=9,
    ),
    CorpusBlock(
        label="u_coffee",
        scope="user",
        content="林晓雨喝美式咖啡,不加糖,习惯要大杯。",
        importance=6,
    ),
    CorpusBlock(
        label="u_tea",
        scope="user",
        content="林晓雨喜欢茉莉奶绿,半糖,去冰。",
        importance=6,
    ),
    CorpusBlock(
        label="u_peanut",
        scope="user",
        content="林晓雨对花生过敏,不能吃任何含花生的甜点。",
        importance=10,
    ),
    CorpusBlock(
        label="u_mango",
        scope="user",
        content="林晓雨对芒果过敏,2026 年 11 月新确认的过敏原。",
        importance=10,
    ),
    CorpusBlock(
        label="u_order_20261103",
        scope="user",
        content="2026-11-03 林晓雨买过三杯燕麦拿铁,订单号 A20261103012。",
        importance=4,
        age_days=45.0,
    ),
    CorpusBlock(
        label="u_order_20261201",
        scope="user",
        content="2026-12-01 林晓雨买了一个芋泥蛋糕,订单号 A20261201045。",
        importance=4,
        age_days=17.0,
    ),
    CorpusBlock(
        label="u_address",
        scope="user",
        content="配送地址是杭州市西湖区文三路 100 号 3 单元 502 室,联系电话尾号 6789。",
        importance=7,
    ),
    CorpusBlock(
        label="u_payment",
        scope="user",
        content="林晓雨平时用微信支付,偶尔使用门店储值卡余额。",
        importance=4,
    ),
    CorpusBlock(
        label="u_coupon",
        scope="user",
        content="林晓雨账户里有一张满 50 减 10 的优惠券,2027-01-31 到期。",
        importance=5,
    ),
    CorpusBlock(
        label="u_device",
        scope="user",
        content="林晓雨通常用 iPhone 15 Pro 在家里 Wi-Fi 上下单。",
        importance=3,
    ),
    CorpusBlock(
        label="u_schedule",
        scope="user",
        content="林晓雨周末上午十点左右到店,工作日早晨买咖啡带走。",
        importance=6,
    ),
    CorpusBlock(
        label="u_review",
        scope="user",
        content="林晓雨愿意写评价,尤其是表扬店员小周。",
        importance=3,
    ),
    # 干扰项:另一个会员的门店 —— 跟「门店」类查询词项高度重合。
    CorpusBlock(
        label="u_other_member_city",
        scope="user",
        content="另一位会员王明浩常去的是南京新街口店,门店编号 2077。",
        importance=5,
    ),
    # ---------------- agent 作用域:门店 / 运营规则 ----------------
    CorpusBlock(
        label="a_refund",
        scope="agent",
        content="退款政策:下单后 7 天内可以无理由退款,凭订单号在小程序提交申请。",
        importance=8,
    ),
    CorpusBlock(
        label="a_invoice",
        scope="agent",
        content="发票政策:可以开电子普通发票,在订单详情页申请抬头,当月订单当月开票。",
        importance=6,
    ),
    CorpusBlock(
        label="a_hours",
        scope="agent",
        content="门店营业时间:每天 07:00 到 21:00,法定节假日不休业。",
        importance=7,
    ),
    CorpusBlock(
        label="a_loyalty",
        scope="agent",
        content="会员体系分银卡、金卡、黑卡三档,累计消费满 1000 元升级金卡。",
        importance=7,
    ),
    CorpusBlock(
        label="a_points",
        scope="agent",
        content="积分规则:每消费 1 元累计 1 积分,100 积分可抵 1 元,积分两年有效。",
        importance=7,
    ),
    CorpusBlock(
        label="a_store_lead",
        scope="agent",
        content="杭州西湖区文三路店的值班店长是周敏,分机号 8012。",
        importance=8,
    ),
    CorpusBlock(
        label="a_lattee",
        scope="agent",
        content="燕麦拿铁使用燕麦奶制作,热饮默认中杯,加浓燕麦奶需额外收费。",
        importance=6,
    ),
    CorpusBlock(
        label="a_cake",
        scope="agent",
        content="芋泥蛋糕含芋头与淡奶油,不含坚果,建议冷藏保存并在 24 小时内食用。",
        importance=6,
    ),
    CorpusBlock(
        label="a_promo",
        scope="agent",
        content="每月 8 号是会员日,当天第二杯半价,不可与门店折扣叠加。",
        importance=7,
    ),
    CorpusBlock(
        label="a_baking",
        scope="agent",
        content="门店每日 05:00 开始烘焙,当天下午三点之后新品面包基本售罄。",
        importance=6,
    ),
    CorpusBlock(
        label="a_delivery",
        scope="agent",
        content="文三路店的配送范围是门店 3 公里以内,超出范围不提供配送服务。",
        importance=7,
    ),
    CorpusBlock(
        label="a_complaint",
        scope="agent",
        content="投诉处理流程:先致歉再核实事实,超过 24 小时未解决的上报区域经理。",
        importance=8,
    ),
    CorpusBlock(
        label="a_workshop",
        scope="agent",
        content="门店每周三下午 15:00 举办手冲咖啡体验课,每场限 8 人,需提前报名。",
        importance=6,
    ),
    # 干扰项:另一家店的店长 —— 跟「店长 / 门店」类查询词项高度重合。
    CorpusBlock(
        label="a_other_store_lead",
        scope="agent",
        content="南京新街口店的值班店长是李涛,分机号 8033。",
        importance=5,
    ),
    # 干扰项:茉莉奶绿其实是季节限定 —— 跟「茉莉奶绿」查询撞词。
    CorpusBlock(
        label="a_tea_seasonal",
        scope="agent",
        content="茉莉奶绿是夏季季节限定产品,每年 6 月到 8 月供应。",
        importance=5,
    ),
    # ---------------- session 作用域:本次会话 ----------------
    CorpusBlock(
        label="s_today_topic",
        scope="session",
        content="今天客户主要在问会员日的优惠力度。",
        importance=6,
    ),
    CorpusBlock(
        label="s_pending",
        scope="session",
        content="上次承诺给客户发一张生日优惠券,目前还没有发出。",
        importance=7,
    ),
    CorpusBlock(
        label="s_prev_complaint",
        scope="session",
        content="客户上一次投诉过配送超时,已经赔付 20 元无门槛券。",
        importance=6,
        age_days=30.0,
    ),
    CorpusBlock(
        label="s_mood",
        scope="session",
        content="客户今天语气比较急躁,可能只是工作忙,回复要先共情。",
        importance=6,
    ),
    CorpusBlock(
        label="s_booking",
        scope="session",
        content="客户预约了周六 14:00 的豆子品鉴会,需要提前准备三支样品。",
        importance=8,
    ),
    # 干扰项:客户只是「提过」想学手冲,并没有报名。
    CorpusBlock(
        label="s_wants_workshop",
        scope="session",
        content="客户提过想学手冲咖啡,但当时并没有报名体验课。",
        importance=4,
    ),
)


CASES: Tuple[EvalCase, ...] = (
    # ---------------- user 作用域 ----------------
    EvalCase(
        case_id="u-store-01",
        query="我常去的是哪家门店?",
        scope="user",
        expected=("u_store",),
        note="问常去门店 —— 应命中 u_store,不该命中 u_other_member_city",
    ),
    EvalCase(
        case_id="u-store-02",
        query="文三路店 门店编号",
        scope="user",
        expected=("u_store",),
        note="关键词式查询",
    ),
    EvalCase(
        case_id="u-store-03",
        query="我的会员等级是什么",
        scope="user",
        expected=("u_store",),
        note="会员等级写在 u_store 里(与门店同一条)",
    ),
    EvalCase(
        case_id="u-coffee-01",
        query="我喝咖啡要加糖吗",
        scope="user",
        expected=("u_coffee",),
        note="不加糖",
    ),
    EvalCase(
        case_id="u-coffee-02",
        query="美式 大杯",
        scope="user",
        expected=("u_coffee",),
        note="关键词式",
    ),
    EvalCase(
        case_id="u-tea-01",
        query="我平时喜欢喝什么茶饮?糖度怎么选",
        scope="user",
        expected=("u_tea",),
        note="干扰项 a_tea_seasonal 不在 user 作用域 —— scope 隔离必须挡住它",
    ),
    EvalCase(
        case_id="u-tea-02",
        query="茉莉奶绿 半糖 去冰",
        scope="user",
        expected=("u_tea",),
        note="关键词式",
    ),
    EvalCase(
        case_id="u-allergy-01",
        query="我有什么过敏原?甜点能推荐吗",
        scope="user",
        expected=("u_peanut",),
        note="花生过敏;芒果那条是另一个过敏原,不在期望里(但召回也不算错)",
    ),
    EvalCase(
        case_id="u-allergy-02",
        query="含花生的东西我能吃吗",
        scope="user",
        expected=("u_peanut",),
        note="关键词式",
    ),
    EvalCase(
        case_id="u-order-01",
        query="我上次买了什么",
        scope="user",
        expected=("u_order_20261201",),
        note="最近的订单是 12-01 那单",
    ),
    EvalCase(
        case_id="u-order-02",
        query="订单号 A20261103012",
        scope="user",
        expected=("u_order_20261103",),
        note="订单号精确匹配",
    ),
    EvalCase(
        case_id="u-order-03",
        query="我买过燕麦拿铁吗",
        scope="user",
        expected=("u_order_20261103",),
    ),
    EvalCase(
        case_id="u-address-01",
        query="配送地址填的哪里?电话多少",
        scope="user",
        expected=("u_address",),
    ),
    EvalCase(
        case_id="u-payment-01",
        query="我一般用什么支付方式",
        scope="user",
        expected=("u_payment",),
    ),
    EvalCase(
        case_id="u-coupon-01",
        query="我账户里有优惠券吗?什么时候过期",
        scope="user",
        expected=("u_coupon",),
    ),
    EvalCase(
        case_id="u-device-01",
        query="我一般用什么设备下单",
        scope="user",
        expected=("u_device",),
    ),
    EvalCase(
        case_id="u-schedule-01",
        query="我什么时候会到店",
        scope="user",
        expected=("u_schedule",),
    ),
    EvalCase(
        case_id="u-review-01",
        query="我之前有评价过吗?写的什么",
        scope="user",
        expected=("u_review",),
    ),
    EvalCase(
        case_id="u-name-01",
        query="我叫什么名字",
        scope="user",
        expected=("u_name",),
    ),
    # ---------------- agent 作用域 ----------------
    EvalCase(
        case_id="a-refund-01",
        query="退款有什么条件?怎么申请",
        scope="agent",
        expected=("a_refund",),
    ),
    EvalCase(
        case_id="a-refund-02",
        query="7 天 无理由退款 订单号",
        scope="agent",
        expected=("a_refund",),
        note="关键词式",
    ),
    EvalCase(
        case_id="a-invoice-01",
        query="能开发票吗?怎么开",
        scope="agent",
        expected=("a_invoice",),
    ),
    EvalCase(
        case_id="a-hours-01",
        query="你们几点开门?节假日休息吗",
        scope="agent",
        expected=("a_hours",),
    ),
    EvalCase(
        case_id="a-loyalty-01",
        query="会员等级怎么区分",
        scope="agent",
        expected=("a_loyalty",),
    ),
    EvalCase(
        case_id="a-points-01",
        query="积分怎么算?能抵钱吗",
        scope="agent",
        expected=("a_points",),
    ),
    EvalCase(
        case_id="a-lead-01",
        query="文三路店的店长是谁",
        scope="agent",
        expected=("a_store_lead",),
        note="干扰项 a_other_store_lead 提到另一家店的店长",
    ),
    EvalCase(
        case_id="a-lead-02",
        query="值班店长 分机",
        scope="agent",
        expected=("a_store_lead",),
    ),
    EvalCase(
        case_id="a-latte-01",
        query="燕麦拿铁用的什么奶?默认多大杯",
        scope="agent",
        expected=("a_lattee",),
    ),
    EvalCase(
        case_id="a-cake-01",
        query="芋泥蛋糕里面有坚果吗",
        scope="agent",
        expected=("a_cake",),
    ),
    EvalCase(
        case_id="a-promo-01",
        query="会员日有什么优惠",
        scope="agent",
        expected=("a_promo",),
    ),
    EvalCase(
        case_id="a-promo-02",
        query="8 号 第二杯半价",
        scope="agent",
        expected=("a_promo",),
        note="关键词式",
    ),
    EvalCase(
        case_id="a-baking-01",
        query="面包几点出炉?下午还有吗",
        scope="agent",
        expected=("a_baking",),
    ),
    EvalCase(
        case_id="a-delivery-01",
        query="配送范围多大?太远能送吗",
        scope="agent",
        expected=("a_delivery",),
    ),
    EvalCase(
        case_id="a-complaint-01",
        query="客户投诉了怎么处理流程",
        scope="agent",
        expected=("a_complaint",),
    ),
    EvalCase(
        case_id="a-workshop-01",
        query="有手冲体验课吗?怎么报名",
        scope="agent",
        expected=("a_workshop",),
    ),
    # ---------------- session 作用域 ----------------
    EvalCase(
        case_id="s-topic-01",
        query="我们今天在聊什么",
        scope="session",
        expected=("s_today_topic",),
    ),
    EvalCase(
        case_id="s-pending-01",
        query="我还有什么没办的事吗",
        scope="session",
        expected=("s_pending",),
    ),
    EvalCase(
        case_id="s-complaint-01",
        query="上次配送超时是怎么赔的",
        scope="session",
        expected=("s_prev_complaint",),
    ),
    EvalCase(
        case_id="s-mood-01",
        query="客户现在心情怎么样?该怎么回",
        scope="session",
        expected=("s_mood",),
    ),
    EvalCase(
        case_id="s-booking-01",
        query="周六品鉴会要准备什么",
        scope="session",
        expected=("s_booking",),
    ),
)


# ---------------------------------------------------------------------------
# 指标(纯函数)
# ---------------------------------------------------------------------------


def recall_at_k(
    retrieved: Sequence[int], expected: Sequence[int], k: int
) -> float:
    """``|retrieved[:k] ∩ expected| / |expected|``。

    ``expected`` 为空 → 返回 1.0(没有期望就没有失分)。
    """
    if not expected:
        return 1.0
    top = set(int(x) for x in retrieved[:k])
    hit = sum(1 for e in expected if int(e) in top)
    return hit / len(expected)


def dcg_at_k(
    retrieved: Sequence[int], expected: Sequence[int], k: int
) -> float:
    """折损累积增益 —— 只对命中的相关块累加 ``1/log2(rank+1)``。

    rank 从 1 起(排在第 1 位贡献 ``1/log2(2) = 1``)。
    """
    rel = set(int(e) for e in expected)
    gain = 0.0
    for i, block_id in enumerate(retrieved[:k]):
        if int(block_id) in rel:
            gain += 1.0 / log2(i + 2)
    return gain


def ndcg_at_k(
    retrieved: Sequence[int], expected: Sequence[int], k: int
) -> float:
    """归一化折损累积增益。

    ``IDCG@k`` = 把全部相关块按理想顺序(排最前)放进去的 DCG。
    没有相关块被召回 → 0.0。
    """
    if not expected:
        return 1.0
    dcg = dcg_at_k(retrieved, expected, k)
    ideal = sum(1.0 / log2(i + 2) for i in range(min(len(expected), k)))
    if ideal <= 0:
        return 0.0
    return dcg / ideal


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


@dataclass
class CaseResult:
    """单条用例的评测结果。"""

    case_id: str
    query: str
    scope: str
    expected: Tuple[int, ...]
    retrieved: Tuple[int, ...]
    recall: float
    ndcg: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "query": self.query,
            "scope": self.scope,
            "expected": list(self.expected),
            "retrieved": list(self.retrieved),
            "recall": round(self.recall, 4),
            "ndcg": round(self.ndcg, 4),
        }


@dataclass
class EvalReport:
    """一次评测的完整报告。"""

    k: int
    cases: List[CaseResult] = field(default_factory=list)

    @property
    def macro_recall(self) -> float:
        """用例级 recall 的算术平均 —— 每个查询权重相同。"""
        if not self.cases:
            return 0.0
        return sum(c.recall for c in self.cases) / len(self.cases)

    @property
    def macro_ndcg(self) -> float:
        if not self.cases:
            return 0.0
        return sum(c.ndcg for c in self.cases) / len(self.cases)

    @property
    def micro_recall(self) -> float:
        """块级 recall —— 所有期望块合在一起算(多命中一条的用例权重更大)。"""
        total = sum(len(c.expected) for c in self.cases)
        if total == 0:
            return 0.0
        hit = sum(
            sum(1 for e in c.expected if e in set(c.retrieved[: self.k]))
            for c in self.cases
        )
        return hit / total

    @property
    def perfect_cases(self) -> int:
        """recall == 1.0 的用例数 —— 「完全命中」的查询占比。"""
        return sum(1 for c in self.cases if c.recall >= 1.0)

    def worst_cases(self, n: int = 5) -> List[CaseResult]:
        """最差的 n 条(按 recall 升序)—— 报告里最该看的就是它们。"""
        return sorted(self.cases, key=lambda c: (c.recall, c.ndcg))[:n]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "k": self.k,
            "macro_recall": round(self.macro_recall, 4),
            "macro_ndcg": round(self.macro_ndcg, 4),
            "micro_recall": round(self.micro_recall, 4),
            "case_count": len(self.cases),
            "perfect_cases": self.perfect_cases,
            "cases": [c.to_dict() for c in self.cases],
        }


# ---------------------------------------------------------------------------
# 运行器
# ---------------------------------------------------------------------------


def _scope_key(run_prefix: str, logical_scope: str) -> str:
    """本次运行里某个逻辑作用域对应的实际 ``scope_key``。

    带 run 前缀 → 每次运行的数据互相隔离,清理时按前缀一把删。
    """
    return f"{run_prefix}:{logical_scope}"


def seed_corpus(
    db: Session,
    *,
    tenant_id: int,
    corpus: Sequence[CorpusBlock] = CORPUS,
    run_prefix: str,
    now: datetime,
) -> Dict[str, int]:
    """把语料写成记忆块,返回 ``label → block id`` 映射。

    **只 flush 不 commit** —— 调用方负责回滚(见 ``cleanup_corpus``),
    这样 dev DB 零污染。
    """
    label_to_id: Dict[str, int] = {}
    for block in corpus:
        scope = SCOPE_TAXONOMY.get(block.scope, block.scope)
        row = AgentMemoryBlock(
            tenant_id=tenant_id,
            scope=scope,
            scope_key=_scope_key(run_prefix, block.scope),
            block_type=block.block_type,
            label=block.label,
            content=block.content,
            version=1,
            importance=block.importance,
            source="import",
            # 显式写 created_at —— recency 才可复现(默认是 server now,
            # 那会让「谁更新」变成时间竞赛)。
            created_at=now - timedelta(days=block.age_days),
        )
        db.add(row)
        label_to_id[block.label] = 0  # 占位,flush 后回填
    db.flush()
    # flush 之后 id 才有值 —— 从 session 里取回来。
    rows = db.execute(
        select(AgentMemoryBlock).where(
            AgentMemoryBlock.scope_key.like(f"{run_prefix}:%")
        )
    ).scalars().all()
    for row in rows:
        label_to_id[row.label] = row.id
    return label_to_id


def cleanup_corpus(db: Session, run_prefix: str) -> int:
    """删掉本次运行写入的所有语料行,返回删除行数。"""
    result = db.execute(
        delete(AgentMemoryBlock).where(
            AgentMemoryBlock.scope_key.like(f"{run_prefix}:%")
        )
    )
    db.commit()
    return int(result.rowcount or 0)


def run_recall_eval(
    db: Session,
    *,
    tenant_id: int = 1,
    corpus: Sequence[CorpusBlock] = CORPUS,
    cases: Sequence[EvalCase] = CASES,
    top_k: int = 5,
    run_prefix: Optional[str] = None,
    now: Optional[datetime] = None,
    cleanup: bool = True,
) -> EvalReport:
    """跑一遍召回评测,返回报告。

    走**真实的** ``MemoryBlockStore.search()`` —— 打分、排序、top_k 截断
    全部是线上那条路径,不是另写一套模拟。

    Args:
        db: 数据库会话(dev DB)。
        tenant_id: 租户 id(默认 1 = default 租户)。
        corpus: 评测语料。
        cases: 标注过的用例。
        top_k: 召回条数(指标里的 ``k``)。
        run_prefix: 本次运行的隔离前缀;不传就随机生成。
        now: recency 的基准时刻;不传用 ``utcnow()``。
        cleanup: 跑完是否删掉语料(测试里传 True,保证 dev DB 零污染)。

    Returns:
        ``EvalReport``。
    """
    prefix = run_prefix or f"recall-eval-{uuid.uuid4().hex[:8]}"
    ref_now = now or datetime.utcnow()

    label_to_id = seed_corpus(
        db,
        tenant_id=tenant_id,
        corpus=corpus,
        run_prefix=prefix,
        now=ref_now,
    )

    store = MemoryBlockStore()
    results: List[CaseResult] = []
    for case in cases:
        scope = SCOPE_TAXONOMY.get(case.scope, case.scope)
        hits = store.search(
            db,
            tenant_id=tenant_id,
            scope=scope,
            scope_key=_scope_key(prefix, case.scope),
            query=case.query,
            top_k=top_k,
            now=ref_now,
        )
        retrieved = tuple(h.block.id for h in hits)
        expected = tuple(
            label_to_id[label] for label in case.expected if label in label_to_id
        )
        results.append(
            CaseResult(
                case_id=case.case_id,
                query=case.query,
                scope=case.scope,
                expected=expected,
                retrieved=retrieved,
                recall=recall_at_k(retrieved, expected, top_k),
                ndcg=ndcg_at_k(retrieved, expected, top_k),
            )
        )

    if cleanup:
        cleanup_corpus(db, prefix)
    else:
        db.commit()

    return EvalReport(k=top_k, cases=results)


# ---------------------------------------------------------------------------
# 导出(供人工审阅 / 标注)
# ---------------------------------------------------------------------------


def export_eval_set() -> Dict[str, Any]:
    """导出评测集(语料 + 用例)成可 JSON 化的结构。

    给「人工标注」用:人读得懂、机器能 diff。产出里没有 block id ——
    id 是运行时才有的,人工标注的是 :attr:`EvalCase.expected` 里的 label。
    """
    return {
        "scopes": dict(SCOPE_TAXONOMY),
        "distractors": list(DISTRACTOR_LABELS),
        "corpus": [
            {
                "label": b.label,
                "scope": b.scope,
                "block_type": b.block_type,
                "importance": b.importance,
                "age_days": b.age_days,
                "content": b.content,
            }
            for b in CORPUS
        ],
        "cases": [
            {
                "case_id": c.case_id,
                "query": c.query,
                "scope": c.scope,
                "expected": list(c.expected),
                "note": c.note,
            }
            for c in CASES
        ],
    }
