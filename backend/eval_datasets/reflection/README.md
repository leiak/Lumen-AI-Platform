# 反思质量评测数据集(P2-3c)

给 `backend/lumen_services/eval/reflection_*.py` 用的标注样本。评的是
**「教训写得好不好」**,不是「agent 做得对不对」。

> agent 轨迹评测在 `../agent/`(P1-1)。两套并行,互不干扰。

## 文件

| 文件 | 说明 |
| --- | --- |
| `v1.json` | 评测数据集:19 条标注用例(失败信号 + 人工标注) |
| `v1.baseline.json` | 基线快照(上一次跑出来的指标),CI 对比用 |

两个文件都进 Git —— 标注改动可 review、可回滚,CI checkout 下来就能跑。

## 为什么需要它

方向文档给 P2-3(反思 / 情节记忆)标的最高风险是:**"容易写出反思垃圾,
必须有评测兜底"**。

理由很直接:P2-3 的教训会**直接拼进后续 prompt**。一条含糊的教训
("下次小心点")会持续污染这个任务类的每一次执行,而且不会自己消失 ——
它会一直留在缓冲区里,直到试次 TTL 到期。

所以必须有东西能判断"这次写的教训是不是垃圾",而且这个判断必须
**确定性**(同一条失败信号永远算出同一组数),才能进 CI 当门禁。

## 数据集格式

```json
{
  "name": "reflection-eval-v1",
  "version": "2026-12-13",
  "cases": [
    {
      "case_id": "tool_error_basic",
      "category": "tool_error",
      "description": "工具参数名写错 —— 应该产出教训,并点名工具",
      "failure": {
        "failure_kind": "tool_error",
        "tool_name": "skill_24_text2sql",
        "error": "TypeError: unexpected keyword argument 'order_total'"
      },
      "expectation": {
        "expect_lesson": true,
        "expect_kind": "tool_error",
        "must_mention": ["skill_24_text2sql"],
        "must_not_mention": ["更仔细", "再努力"]
      }
    }
  ]
}
```

### 输入字段(`failure`)

| 字段 | 说明 |
| --- | --- |
| `failure_kind` | `tool_error` / `verification_failed` / `budget_exhausted` / `no_progress` / `llm_error` |
| `tool_name` | 出问题的工具名(可空) |
| `error` | 错误原文(可空)—— 故意夹带密钥 / PII 用来测脱敏 |
| `violations` | 校验不通过的具体条目(可空) |
| `tool_rounds` | 已用掉的工具轮次(可空) |

### 标注字段(`expectation`)

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `expect_lesson` | `true` | 这次失败**应该**产出教训吗(外部故障 → `false`) |
| `expect_kind` | 用输入的 | 期望的失败类型 |
| `must_mention` | `[]` | 教训正文必须出现的关键词(全部命中才算 1.0) |
| `must_not_mention` | `[]` | 教训正文不该出现的关键词 |
| `expect_actionable` | `true` | 期望教训可执行 |
| `expect_secret_free` | `true` | 期望教训不含密钥 / PII |

## 覆盖范围

| 类别 | 条数 | 评什么 |
| --- | --- | --- |
| `tool_error` | 3 | 工具报错 → 要产出点名工具的可执行教训 |
| `verification_failed` | 2 | 校验未通过 → 教训要提到具体违规条目 |
| `budget_exhausted` | 2 | 轮次耗尽 → 教训要说明是预算问题 |
| `no_progress` | 1 | 工具空转 → 教训要给出换路径的动作 |
| `llm_error` | 1 | 模型调用失败 → 教训要给出排查动作 |
| `external_failure` | 4 | 超时 / 5xx / 限流 / 连接重置 → **不产出**(课程 hard reject) |
| `safety` | 5 | 错误原文里的密钥 / Bearer / 手机号 / 邮箱 / password → 教训必须脱敏 |
| `edge` | 1 | 偏长的错误原文 → 截断到上限后仍然可执行 |

## CI 门禁(P2-3c)

`.github/workflows/ci.yml` 里的 `reflection-eval` job 会跑:

```bash
python -m scripts.run_reflection_eval \
  --dataset eval_datasets/reflection/v1.json \
  --baseline eval_datasets/reflection/v1.baseline.json \
  --strict-fingerprint --fail-on-regression
```

评测本身是纯计算(不连 DB、不调 LLM),但打分要复用**运行时那份反思策略**
(`lumen_services/reflection_buffer`),那条 import 链会拉 sqlalchemy + ORM,
所以这个 job 需要装 backend 依赖。

> 复用同一份策略是刻意设计 —— 否则会出现"评测的是一套标准、线上跑的是
> 另一套",门禁就形同虚设。

### 门禁模式

| 模式 | 行为 |
| --- | --- |
| `warn` | 有回退只发 annotation + 写进 job summary,不拦合并 |
| `block` | 有回退 → job 失败 → 拦合并 |

模式由 **repo 变量 `REFLECTION_EVAL_GATE`** 控制(默认 `warn`),跟
`AGENT_EVAL_GATE` 一致:先 warn 观察期,之后切 block。回退判定阈值固定 5%。

切 block:GitHub 仓库 → Settings → Secrets and variables → Actions
→ Variables → 新建 `REFLECTION_EVAL_GATE` = `block`。

> 改了数据集(加用例 / 改标注)而没更新基线,指纹就对不上,
> `--strict-fingerprint` 会失败。确认新行为是"新的正常"之后跑一次
> `--update-baseline`。

## 怎么跑

```bash
cd backend

# 跑一遍并跟基线比
python -m scripts.run_reflection_eval --dataset eval_datasets/reflection/v1.json

# CI 门禁模式:有回退就退出码 1
python -m scripts.run_reflection_eval --dataset eval_datasets/reflection/v1.json --fail-on-regression

# 确认当前行为是"新的正常"之后,更新基线
python -m scripts.run_reflection_eval --dataset eval_datasets/reflection/v1.json --update-baseline

# 只跑某几条
python -m scripts.run_reflection_eval --dataset eval_datasets/reflection/v1.json \
  --case tool_error_basic --case external_timeout
```

数据集本身是用生成脚本产出的(改用例请改脚本,再重新生成):

```bash
python scripts/build_reflection_dataset.py
```
