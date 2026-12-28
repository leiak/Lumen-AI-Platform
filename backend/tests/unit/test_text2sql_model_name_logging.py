"""Text2Sql 的 LLM 调用日志必须记下**实际调用的模型名**。

背景(2026-12-28 大屏验收时发现):``Text2SqlEngine._write_log`` 之前是
去 ``model_configs`` 里反查 ``model_type == 'chat'`` 的第一行来填
``llm_call_logs.model_name`` —— 但这张表压根没有 ``model_type='chat'``
的行(实际值只有 openai/minimax/ollama/edge/piper/lumen_subtitle),
于是 ``cfg`` 恒为 ``None``,``model_name`` 恒为 ``"unknown"``。

后果:大屏「按模型拆分」里 text2sql 调用全部堆在 unknown 分组,
运维看不出这些调用到底是哪个模型跑的;而且每次 LLM 调用还白白多查一次
``model_configs``。

修法:把实际调用的模型(``TEXT2SQL_MODEL_TYPE`` / ``TEXT2SQL_MODEL_NAME``)
直接传给 ``_write_log``,不再从配置表反推。
"""
from lumen_services.text2sql.engine import (
    TEXT2SQL_MODEL_NAME,
    TEXT2SQL_MODEL_TYPE,
    Text2SqlEngine,
)


class _ExplodingDB:
    """任何查询都抛异常。

    用来证明 ``_write_log`` **不再查 model_configs** —— 之前那段反推逻辑
    会调用 ``self.db.query(ModelConfig)``,这里会直接炸。
    """

    def query(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("_write_log 不应该再查询 model_configs")


class _CapturingLoggingService:
    """捕获 ``log_call`` 的 kwargs。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def log_call(self, db, **kwargs):  # noqa: ANN001, ANN003
        self.calls.append(kwargs)
        return None


def _make_engine() -> Text2SqlEngine:
    # 绕过 __init__:它会构造 SchemaInspector(要碰 db),
    # 而本用例只关心 _write_log 的日志写入。
    engine = Text2SqlEngine.__new__(Text2SqlEngine)
    engine.db = _ExplodingDB()  # type: ignore[assignment]
    return engine


def _write_log(engine: Text2SqlEngine, monkeypatch) -> dict:
    service = _CapturingLoggingService()
    monkeypatch.setattr(
        "lumen_services.text2sql.engine.get_llm_call_logging_service",
        lambda: service,
    )
    engine._write_log(
        ctx=_ctx(),
        system_prompt="sys",
        user_prompt="usr",
        raw="SELECT 1",
        finish_reason="stop",
        duration_ms=12,
        status="success",
        error_type=None,
        error_message=None,
        model_type=TEXT2SQL_MODEL_TYPE,
        model_name=TEXT2SQL_MODEL_NAME,
    )
    assert len(service.calls) == 1, "应该写且只写一条 LLMCallLog"
    return service.calls[0]


def _ctx():
    from lumen_core.llm_call_context import LLMCallContext

    return LLMCallContext(
        call_id="call-1",
        trace_id="trace-1",
        parent_call_id=None,
        call_type="text2sql.generate",
        call_index=0,
        tenant_id=1,
        user_id=1,
        client_app="test",
    )


def test_write_log_records_actual_model_name(monkeypatch):
    """日志里的 model_name 必须是实际调用的模型,不是 'unknown'。"""
    engine = _make_engine()
    kwargs = _write_log(engine, monkeypatch)

    assert kwargs["model_name"] == TEXT2SQL_MODEL_NAME == "qwen2.5:0.5b"
    assert kwargs["model_type"] == TEXT2SQL_MODEL_TYPE == "ollama"
    assert kwargs["model_name"] != "unknown"


def test_write_log_does_not_query_model_configs(monkeypatch):
    """不能再从 model_configs 反查模型名(查不到 + 多一次查询)。"""
    engine = _make_engine()
    # _ExplodingDB.query() 会抛 AssertionError;这里不炸即通过。
    _write_log(engine, monkeypatch)


def test_engine_uses_the_same_model_it_logs(monkeypatch):
    """引擎实际 create_chat_model 用的模型,必须跟日志里记的一致。

    这是最关键的一条:如果两边对不上,日志依然是错的
    (比如引擎改成用别的模型,日志还写 qwen2.5:0.5b)。
    """
    captured: dict = {}

    def _fake_create_chat_model(**kwargs):
        captured.update(kwargs)
        raise RuntimeError("stop here")  # 造模型这一步不是本用例重点

    monkeypatch.setattr(
        "lumen_services.text2sql.engine.create_chat_model", _fake_create_chat_model
    )
    engine = _make_engine()
    try:
        engine._invoke_llm(
            call_type="text2sql.generate",
            system_prompt="sys",
            user_prompt="usr",
            user_id=1,
            tenant_id=1,
            trace_id="trace-1",
            client_app="test",
            call_index=0,
            parent_call_id=None,
        )
    except Exception:
        pass  # noqa: BLE001 —— create_chat_model 被我们故意打断

    assert captured.get("model_type") == TEXT2SQL_MODEL_TYPE
    assert captured.get("model_name") == TEXT2SQL_MODEL_NAME
