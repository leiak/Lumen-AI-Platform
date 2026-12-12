"""M37 — RAG 评测服务包。

子模块:

- ``metrics`` — 纯数学检索指标 + LLM judge 答案指标
- ``judge`` — LLM-as-judge 客户端(call_type=eval_judge,trace 自动落库)
- ``runner`` — 主评测循环(per-item commit + 续跑)
- ``report`` — 聚合 metrics_json + 生成 Markdown 报告
- ``compare`` — 两 run 对比(delta + winners)

P1-1(2026-12-12)新增 **agent 级评测** 子模块(不绑 KB,不调 LLM,
纯轨迹打分,给 CI 门禁用):

- ``agent_metrics`` — 轨迹 / 结果 / 护栏三类指标(纯函数)
- ``agent_cases`` — 数据集加载 / 保存 / 指纹 + 从 DB 导出轨迹
- ``agent_runner`` — 跑一批用例并聚合
- ``agent_compare`` — 基线快照 + 回退判定(阈值 5%)

Spec: docs-internal/superpowers/specs/m37-rag-evaluation.md
Plan: docs-internal/superpowers/plans/m37-plan.md CP3/CP4
"""
