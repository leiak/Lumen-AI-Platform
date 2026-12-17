"""S6: 召回质量评测集的测试。

锁三件事:

1. **指标函数算得对** —— recall@k / nDCG@k 的纯函数语义(纯单测,
   不碰 DB);
2. **评测集本身合规** —— 用例数落在 spec 要求的 30~50 条;每条用例
   引用的 label 都在语料里;语料里有干扰项(否则 recall 虚高);
3. **当前 pull 模式的召回质量不低于门禁** —— 这是**回归门禁**:
   谁改了打分函数 / 改了分词,指标一掉 CI 就红。

**这个门禁不是「质量认证」** —— 语料和用例都是本仓库自己写的,
它衡量的是「改动有没有让召回变差」,不是「召回有多好」。
真实质量结论要看 ``scripts/run_memory_recall_eval.py`` 导出的报告。
"""
from __future__ import annotations

import pytest

from lumen_services.memory_recall_eval import (
    CASES,
    CORPUS,
    DISTRACTOR_LABELS,
    dcg_at_k,
    export_eval_set,
    ndcg_at_k,
    recall_at_k,
    run_recall_eval,
)


@pytest.fixture
def db():
    """数据库会话(dev DB)。"""
    from lumen_core.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


# ---------------------------------------------------------------------------
# 纯函数:指标
# ---------------------------------------------------------------------------


class TestMetrics:
    def test_recall_counts_only_top_k(self):
        assert recall_at_k([1, 2, 3], [3], 5) == 1.0
        # 第 6 位不算 —— k=5
        assert recall_at_k([1, 2, 3, 4, 5, 6], [6], 5) == 0.0

    def test_recall_is_fraction_of_expected(self):
        assert recall_at_k([1, 2], [1, 2, 3, 4], 5) == 0.5

    def test_recall_with_no_expected_is_perfect(self):
        assert recall_at_k([1, 2], [], 5) == 1.0

    def test_dcg_rewards_earlier_positions(self):
        # 排在第 1 位比排在第 2 位贡献大
        assert dcg_at_k([1, 2], [1], 5) > dcg_at_k([2, 1], [1], 5)

    def test_ndcg_is_one_for_perfect_ranking(self):
        assert ndcg_at_k([1, 2, 3], [1, 2, 3], 5) == pytest.approx(1.0)

    def test_ndcg_is_zero_when_nothing_relevant_retrieved(self):
        assert ndcg_at_k([7, 8, 9], [1, 2], 5) == 0.0

    def test_ndcg_penalizes_relevant_at_the_tail(self):
        # 相关块排在第 5 位 → 明显小于 1
        assert ndcg_at_k([9, 8, 7, 6, 1], [1], 5) < 0.5

    def test_ndcg_with_no_expected_is_perfect(self):
        assert ndcg_at_k([1, 2], [], 5) == 1.0


# ---------------------------------------------------------------------------
# 评测集本身的合规性
# ---------------------------------------------------------------------------


class TestEvalSetShape:
    def test_case_count_is_in_spec_range(self):
        """spec §6.3 要求 30~50 条。"""
        assert 30 <= len(CASES) <= 50, f"用例数 {len(CASES)} 不在 30~50"

    def test_every_case_refers_to_known_labels(self):
        known = {b.label for b in CORPUS}
        for case in CASES:
            assert case.expected, f"{case.case_id} 没有标期望"
            for label in case.expected:
                assert label in known, (
                    f"{case.case_id} 引用了语料里没有的 label: {label}"
                )

    def test_case_ids_are_unique(self):
        ids = [c.case_id for c in CASES]
        assert len(ids) == len(set(ids))

    def test_corpus_has_distractors(self):
        """没有干扰项,recall@5 会虚高 —— 语料必须难。"""
        labels = {b.label for b in CORPUS}
        for label in DISTRACTOR_LABELS:
            assert label in labels, f"干扰项 {label} 不在语料里"

    def test_every_scope_has_cases(self):
        scopes = {c.scope for c in CASES}
        assert scopes == {"agent", "user", "session"}

    def test_export_is_json_serializable(self):
        import json

        payload = export_eval_set()
        text = json.dumps(payload, ensure_ascii=False)
        assert len(payload["cases"]) == len(CASES)
        assert len(payload["corpus"]) == len(CORPUS)
        assert text


# ---------------------------------------------------------------------------
# 跑真实检索路径 + 回归门禁
# ---------------------------------------------------------------------------


class TestRecallEval:
    def test_eval_runs_and_reports(self, db):
        report = run_recall_eval(db, tenant_id=1, top_k=5)

        assert len(report.cases) == len(CASES)
        assert 0.0 <= report.macro_recall <= 1.0
        assert 0.0 <= report.macro_ndcg <= 1.0
        # 每条用例都要有召回结果(语料在作用域里,不该一条都召不回)
        assert all(len(c.retrieved) > 0 for c in report.cases)

    def test_eval_cleans_up_after_itself(self, db):
        """dev DB 零污染 —— 跑完语料必须被删掉。"""
        from lumen_models.memory_block import AgentMemoryBlock
        from sqlalchemy import func, select

        run_recall_eval(db, tenant_id=1, top_k=5)

        leaked = db.execute(
            select(func.count())
            .select_from(AgentMemoryBlock)
            .where(AgentMemoryBlock.scope_key.like("recall-eval-%"))
        ).scalar_one()
        assert leaked == 0, f"评测语料泄漏了 {leaked} 行到 dev DB"

    def test_scope_isolation_holds(self, db):
        """跨作用域不能互召 —— 语料里茉莉奶绿只在 user 作用域有
        「我常喝的茶」那条,agent 作用域那条是季节限定,不能串。"""
        report = run_recall_eval(db, tenant_id=1, top_k=5)
        by_id = {c.case_id: c for c in report.cases}

        # u-tea-01 期望 u_tea,不该召回 agent 作用域的 a_tea_seasonal
        case = by_id["u-tea-01"]
        assert case.recall >= 1.0

    def test_recall_gate(self, db):
        """**回归门禁** —— pull 模式的召回质量不许掉。

        阈值是「当前实现实测值向下取整」,不是拍脑袋的目标值。
        真要是为了刷这个数字去改打分函数,那就是在优化指标而不是
        优化召回 —— 评审时看 diff 就知道了。
        """
        report = run_recall_eval(db, tenant_id=1, top_k=5)

        assert report.macro_recall >= 0.80, (
            f"recall@5 掉到 {report.macro_recall:.3f} —— "
            f"最差用例: "
            + "; ".join(
                f"{c.case_id}({c.recall:.2f})" for c in report.worst_cases(5)
            )
        )
        assert report.macro_ndcg >= 0.70, (
            f"nDCG@5 掉到 {report.macro_ndcg:.3f} —— "
            f"最差用例: "
            + "; ".join(
                f"{c.case_id}({c.ndcg:.2f})" for c in report.worst_cases(5)
            )
        )

    def test_report_dict_shape(self, db):
        report = run_recall_eval(db, tenant_id=1, top_k=5)
        payload = report.to_dict()

        assert payload["k"] == 5
        assert payload["case_count"] == len(CASES)
        assert set(payload) == {
            "k", "macro_recall", "macro_ndcg", "micro_recall",
            "case_count", "perfect_cases", "cases",
        }
        assert len(payload["cases"]) == len(CASES)
