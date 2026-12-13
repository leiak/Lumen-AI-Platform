"""Tests for the optional LLM self-reflector (P2-3c).

课程 phase 14 lesson 03 的 Reflexion = Actor + Evaluator + Self-Reflector
+ Episodic Memory。本项目前三块里最后一块就是这里。

**判定与执行分离(lesson 38)**:模型只负责"生成正文",能不能进缓冲区
由确定性质量门决定。所以这里重点测三件事:

1. **模型输出清洗** —— 只留那一句话,去掉引号 / 解释 / 换行;
2. **绝不 raise** —— 自反思器挂了聊天主链路不能跟着挂(返回空串,
   由调用方回退到确定性模板);
3. **开关与降级** —— 默认关;独立模型构造失败要退回 agent 的模型。

不调真模型 —— 用假的 ChatModel(有 ``.invoke``)替身。
"""

from __future__ import annotations

from lumen_services.reflection_buffer import (
    FailureSignal,
    evaluate_reflection,
)
from lumen_services.reflection_llm import (
    DEFAULT_TIMEOUT_S,
    REFLECTOR_PROMPT,
    SelfReflector,
    build_reflector,
    build_reflector_prompt,
    clean_reflection,
    reflector_settings,
)


class _FakeResponse:
    """假的 LangChain ChatModel 返回值。"""

    def __init__(self, content: str) -> None:
        self.content = content


class _FakeModel:
    """假的 ChatModel —— 只实现 ``invoke``。"""

    def __init__(self, content: str = "", *, raises: bool = False) -> None:
        self.content = content
        self.raises = raises
        self.calls: list = []

    def invoke(self, messages):
        self.calls.append(messages)
        if self.raises:
            raise RuntimeError("模型挂了")
        return _FakeResponse(self.content)


def _signal() -> FailureSignal:
    """一次典型的工具报错。"""
    return FailureSignal(
        kind="tool_error",
        tool_name="skill_24_text2sql",
        error="TypeError: unexpected keyword argument 'order_total'",
    )


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def test_reflector_disabled_by_default() -> None:
    """默认关 —— LLM 反思要显式开。"""
    cfg = reflector_settings()
    assert cfg.enabled is False
    assert cfg.temperature == 0.0
    assert cfg.timeout_s == DEFAULT_TIMEOUT_S


def test_build_reflector_returns_none_when_disabled(monkeypatch) -> None:
    """开关关着 → 不构造自反思器。"""
    import lumen_services.reflection_llm as mod

    monkeypatch.setattr(
        mod,
        "reflector_settings",
        lambda: mod.ReflectorSettings(enabled=False),
    )

    class _Service:
        chat_model = _FakeModel("x")

    assert build_reflector(_Service()) is None


def test_build_reflector_returns_none_without_model(monkeypatch) -> None:
    """服务没有模型 → 返回 None(不能瞎造)。"""
    import lumen_services.reflection_llm as mod

    monkeypatch.setattr(
        mod,
        "reflector_settings",
        lambda: mod.ReflectorSettings(enabled=True),
    )

    class _Service:
        chat_model = None

    assert build_reflector(_Service()) is None


def test_build_reflector_uses_independent_model(monkeypatch) -> None:
    """有独立模型配置时 → 用独立模型(避免"自己夸自己")。"""
    import lumen_services.reflection_llm as mod
    import lumen_services.model_loader as loader

    created = {}

    def fake_create_chat_model(**kwargs):
        created.update(kwargs)
        return _FakeModel("独立模型")

    monkeypatch.setattr(
        mod,
        "reflector_settings",
        lambda: mod.ReflectorSettings(
            enabled=True, model_name="qwen2.5:7b", temperature=0.0, timeout_s=9.0,
        ),
    )
    monkeypatch.setattr(loader, "create_chat_model", fake_create_chat_model)

    class _Service:
        chat_model = _FakeModel("agent 模型")
        _model_kwargs = {
            "model_type": "ollama",
            "model_name": "qwen2.5:7b",
            "base_url": "http://localhost:11434",
            "api_key": "",
        }

    reflector = build_reflector(_Service())
    assert reflector is not None
    assert created["model_type"] == "ollama"
    assert created["model_name"] == "qwen2.5:7b"
    assert created["temperature"] == 0.0
    assert created["timeout"] == 9


def test_build_reflector_falls_back_when_independent_model_fails(monkeypatch) -> None:
    """独立模型构造失败 → 退回 agent 的模型,不要整条反思挂掉。"""
    import lumen_services.reflection_llm as mod
    import lumen_services.model_loader as loader

    def boom(**_kwargs):
        raise RuntimeError("模型不存在")

    monkeypatch.setattr(
        mod,
        "reflector_settings",
        lambda: mod.ReflectorSettings(enabled=True, model_name="nope"),
    )
    monkeypatch.setattr(loader, "create_chat_model", boom)

    agent_model = _FakeModel("agent 模型")

    class _Service:
        chat_model = agent_model
        _model_kwargs = {
            "model_type": "ollama",
            "model_name": "qwen2.5:7b",
            "base_url": None,
            "api_key": "",
        }

    reflector = build_reflector(_Service())
    assert reflector is not None
    assert reflector.model is agent_model


# ---------------------------------------------------------------------------
# prompt
# ---------------------------------------------------------------------------


def test_reflector_prompt_contains_context() -> None:
    """prompt 里要带上工具名 / 错误信息,否则模型无从总结。"""
    prompt = build_reflector_prompt(_signal())
    assert "skill_24_text2sql" in prompt
    assert "order_total" in prompt
    assert "因为" in prompt and "下次" in prompt


def test_reflector_prompt_handles_missing_fields() -> None:
    """工具名 / 错误都缺 → 用占位符,不能抛异常。"""
    prompt = build_reflector_prompt(
        FailureSignal(kind="tool_error", tool_name=None, error=None)
    )
    assert "(未提供)" in prompt
    assert "(无)" in prompt


def test_reflector_prompt_has_hard_requirements() -> None:
    """prompt 里写死三条硬要求(可执行 / 不带密钥 / 单句)。"""
    assert "更仔细" in REFLECTOR_PROMPT  # 明确禁止的写法
    assert "密钥" in REFLECTOR_PROMPT
    assert "一句中文" in REFLECTOR_PROMPT


# ---------------------------------------------------------------------------
# 输出清洗
# ---------------------------------------------------------------------------


def test_clean_reflection_keeps_first_line() -> None:
    """模型"热情过头"写了两行 → 只留第一句。"""
    text = "本次任务没能完成,因为参数名写错了;下次先核对参数名。\n\n另外补充一点说明。"
    assert clean_reflection(text) == "本次任务没能完成,因为参数名写错了;下次先核对参数名。"


def test_clean_reflection_strips_wrap_chars() -> None:
    """去掉引号 / 反引号等包裹字符。"""
    assert clean_reflection('"本次任务没能完成,因为参数名写错了;下次先核对参数名。"') == (
        "本次任务没能完成,因为参数名写错了;下次先核对参数名。"
    )
    assert clean_reflection("`本次任务没能完成`") == "本次任务没能完成"


def test_clean_reflection_collapses_whitespace() -> None:
    """内部多余空白压成单空格。"""
    assert clean_reflection("本次   任务\t没能完成") == "本次 任务 没能完成"


def test_clean_reflection_truncates() -> None:
    """超长 → 截断到上限。"""
    assert len(clean_reflection("a" * 900, max_chars=100)) == 100


def test_clean_reflection_empty() -> None:
    """空输入 → 空串。"""
    assert clean_reflection("") == ""
    assert clean_reflection("   \n  \n ") == ""


# ---------------------------------------------------------------------------
# 自反思器
# ---------------------------------------------------------------------------


def test_self_reflector_returns_cleaned_text() -> None:
    """正常路径:模型输出被清洗后返回。"""
    model = _FakeModel('"本次任务没能完成,因为 skill_24_text2sql 参数名写错了;下次先核对参数名。"')
    reflector = SelfReflector(model)

    out = reflector.reflect(_signal())
    assert out.startswith("本次任务没能完成")
    assert not out.endswith('"')
    assert len(model.calls) == 1


def test_self_reflector_never_raises() -> None:
    """模型抛异常 → 返回空串,绝不把异常抛给聊天主链路。"""
    reflector = SelfReflector(_FakeModel(raises=True))
    assert reflector.reflect(_signal()) == ""


def test_self_reflector_empty_output() -> None:
    """模型返回空 → 空串。"""
    reflector = SelfReflector(_FakeModel(""))
    assert reflector.reflect(_signal()) == ""


def test_self_reflector_uses_user_role() -> None:
    """按 user 角色发问(跟 agent_verifier 的调用习惯一致)。"""
    model = _FakeModel("本次任务没能完成,因为参数名写错了;下次先核对参数名。")
    reflector = SelfReflector(model)
    reflector.reflect(_signal())

    messages = model.calls[0]
    assert messages[0]["role"] == "user"
    assert "skill_24_text2sql" in messages[0]["content"]


# ---------------------------------------------------------------------------
# 质量门兜底
# ---------------------------------------------------------------------------


def test_llm_output_failing_gate_falls_back_to_template() -> None:
    """LLM 写的空话 → 被质量门拒 → 自动回退到确定性模板。"""
    signal = _signal()
    decision = evaluate_reflection(
        signal, content="下次更仔细一点,再努力一些。"
    )
    assert decision.accepted is True
    assert "更仔细" not in decision.content
    # 回退后仍然是可执行的模板正文
    assert "下次" in decision.content


def test_llm_output_with_secret_is_rejected_and_falls_back() -> None:
    """LLM 写的教训里夹带密钥 → 拒收 → 回退到模板(模板已脱敏)。"""
    signal = _signal()
    decision = evaluate_reflection(
        signal,
        content="本次任务没能完成,因为调用时用了 key sk-abcdefghijklmnopqrstuvwxyz012345;"
                "下次先读文档。",
    )
    assert decision.accepted is True
    assert "sk-abcdefghijklmnopqrstuvwxyz012345" not in decision.content


def test_reflector_output_feeds_evaluate_reflection() -> None:
    """端到端:自反思器的输出直接喂给质量门,能通过就采纳。"""
    reflector = SelfReflector(
        _FakeModel(
            "本次任务没能完成,因为 skill_24_text2sql 不接受 order_total 参数;"
            "下次先查 skill_24_text2sql 的参数表再调用。"
        )
    )
    content = reflector.reflect(_signal())
    decision = evaluate_reflection(_signal(), content=content)
    assert decision.accepted is True
    assert decision.content == content
