"""Regression tests for the Ollama embedding keep-alive capability probe.

**事故(2026-12-19)**:Ollama 默认 ``OLLAMA_KEEP_ALIVE=5m`` —— embedding
模型空闲 5 分钟就被卸载,下次调用要重新加载。本机实测**冷加载 33~43 秒**
(热的时候 0.8~2 秒)。知识库检索的超时是 30 秒,于是「冷启动后的第一个
提问」必然超时 → 上下文被静默丢空 → 模型在零资料的情况下胡编。

修法:embedding 调用带 ``keep_alive``,让模型常驻。

**第二次踩坑(2026-12-20 部署后第一次实测)**:探针只看了「参数在不在」,
没看**类型**。langchain-ollama 1.0.0 的签名里确实有 ``keep_alive``,
但类型是 ``int | None``(秒),不是 Ollama 原生的 ``"30m"`` 字符串 ——
直接塞字符串被 pydantic 拒掉:

    1 validation error for OllamaEmbeddings
    keep_alive  Input should be a valid integer, unable to parse string
                as an integer [type=int_parsing, input_value='30m']

embedding 构造失败 → 知识库检索全线报错。所以探针必须探**类型**。
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest


class TestKeepAliveKindProbe:
    def test_no_parameter_is_none(self):
        """老版本(0.2.x)根本没有 keep_alive。"""
        from lumen_services import embedding_factory

        embedding_factory._ollama_keep_alive_kind.cache_clear()
        with patch.object(
            embedding_factory.inspect, "signature", lambda obj: {}
        ):
            assert embedding_factory._ollama_keep_alive_kind() == "none"
        embedding_factory._ollama_keep_alive_kind.cache_clear()

    def test_int_parameter_is_int(self):
        """langchain-ollama 1.0.x:``keep_alive: int | None``(秒)。"""
        from lumen_services import embedding_factory

        embedding_factory._ollama_keep_alive_kind.cache_clear()
        sig = SimpleNamespace(
            parameters={"keep_alive": SimpleNamespace(annotation=int | None)}
        )
        with patch.object(
            embedding_factory.inspect, "signature", lambda obj: sig
        ):
            assert embedding_factory._ollama_keep_alive_kind() == "int"
        embedding_factory._ollama_keep_alive_kind.cache_clear()

    def test_str_parameter_is_str(self):
        """将来某个版本改成 Ollama 原生写法(``"30m"``)。"""
        from lumen_services import embedding_factory

        embedding_factory._ollama_keep_alive_kind.cache_clear()
        sig = SimpleNamespace(
            parameters={"keep_alive": SimpleNamespace(annotation=str | None)}
        )
        with patch.object(
            embedding_factory.inspect, "signature", lambda obj: sig
        ):
            assert embedding_factory._ollama_keep_alive_kind() == "str"
        embedding_factory._ollama_keep_alive_kind.cache_clear()

    def test_probe_result_is_cached(self):
        """探针只探一次(lru_cache)—— 签名不会在进程内变。"""
        from lumen_services import embedding_factory

        embedding_factory._ollama_keep_alive_kind.cache_clear()
        calls = []

        def _fake_signature(obj):
            calls.append(obj)
            return SimpleNamespace(
                parameters={"keep_alive": SimpleNamespace(annotation=int | None)}
            )

        with patch.object(
            embedding_factory.inspect, "signature", _fake_signature
        ):
            first = embedding_factory._ollama_keep_alive_kind()
            second = embedding_factory._ollama_keep_alive_kind()
        assert first == "int" and second == "int"
        assert len(calls) == 1
        embedding_factory._ollama_keep_alive_kind.cache_clear()


class TestKeepAliveSecondsParsing:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("30m", 1800),
            ("2h", 7200),
            ("90s", 90),
            ("600", 600),
            ("-1", -1),
            ("1d", 86400),
        ],
    )
    def test_parses_durations(self, raw, expected):
        from lumen_services.embedding_factory import _parse_keep_alive_seconds

        assert _parse_keep_alive_seconds(raw) == expected

    @pytest.mark.parametrize("raw", ["", "abc", "30x", "m"])
    def test_rejects_garbage(self, raw):
        from lumen_services.embedding_factory import _parse_keep_alive_seconds

        assert _parse_keep_alive_seconds(raw) is None


class TestKeepAliveKwargs:
    def test_int_version_gets_seconds(self):
        """int 版本 → 传秒数(int),不是字符串。"""
        from lumen_services import embedding_factory

        with patch.object(
            embedding_factory, "_ollama_keep_alive_kind", return_value="int"
        ):
            kwargs = embedding_factory.ollama_embed_extra_kwargs()
        assert kwargs == {"keep_alive": 1800}
        assert isinstance(kwargs["keep_alive"], int)

    def test_str_version_gets_string(self):
        """str 版本 → 原样传字符串。"""
        from lumen_services import embedding_factory

        with patch.object(
            embedding_factory, "_ollama_keep_alive_kind", return_value="str"
        ):
            kwargs = embedding_factory.ollama_embed_extra_kwargs()
        assert kwargs == {
            "keep_alive": embedding_factory.settings.OLLAMA_EMBED_KEEP_ALIVE
        }

    def test_unsupported_version_returns_empty_kwargs(self):
        """老版本没有 keep_alive → 静默忽略,不能让 embedding 全挂。"""
        from lumen_services import embedding_factory

        with patch.object(
            embedding_factory, "_ollama_keep_alive_kind", return_value="none"
        ):
            kwargs = embedding_factory.ollama_embed_extra_kwargs()
        assert kwargs == {}

    def test_empty_setting_returns_empty_kwargs(self):
        """配置留空 → 不传 keep_alive(用 Ollama 自己的默认策略)。"""
        from lumen_services import embedding_factory

        with patch.object(
            embedding_factory.settings, "OLLAMA_EMBED_KEEP_ALIVE", ""
        ):
            kwargs = embedding_factory.ollama_embed_extra_kwargs()
        assert kwargs == {}

    def test_unparseable_setting_returns_empty_kwargs(self):
        """配置写错 → 不传,而不是传个会让 pydantic 炸掉的值。"""
        from lumen_services import embedding_factory

        with patch.object(
            embedding_factory.settings, "OLLAMA_EMBED_KEEP_ALIVE", "半小时"
        ):
            with patch.object(
                embedding_factory, "_ollama_keep_alive_kind", return_value="int"
            ):
                kwargs = embedding_factory.ollama_embed_extra_kwargs()
        assert kwargs == {}


class TestKeepAliveAppliedToEmbeddings:
    def test_ollama_embeddings_receives_keep_alive(self):
        """走 factory 的 Ollama 分支时,keep_alive 真的传进了构造函数。"""
        from lumen_services import embedding_factory

        captured = {}

        class FakeEmbeddings:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            def embed_query(self, text):
                return [0.0] * 4

        with patch.object(embedding_factory, "OllamaEmbeddings", FakeEmbeddings), \
             patch.object(embedding_factory, "_ollama_keep_alive_kind", return_value="int"), \
             patch.object(embedding_factory, "LoggingEmbeddings", lambda emb, **kw: emb):
            cfg = _fake_model_config(model_type="ollama")
            emb, dim = embedding_factory.get_embeddings_for_config(1, _FakeDb(cfg))
        embedding_factory.invalidate_cache()

        assert "keep_alive" in captured
        assert captured["keep_alive"] == 1800
        assert isinstance(captured["keep_alive"], int)
        assert dim == 4

    def test_legacy_es_vector_store_fallback_also_gets_keep_alive(self):
        """ES store 的 legacy fallback 也要带 keep_alive。"""
        import inspect

        from lumen_tools import es_vector_store

        src = inspect.getsource(es_vector_store.ElasticsearchVectorStore._get_embedding)
        assert "ollama_embed_extra_kwargs" in src


def _fake_model_config(model_type="ollama"):
    """A minimal ModelConfig-like object."""

    class _Cfg:
        id = 1
        model_type = "ollama"
        model_name = "nomic-embed-text"
        base_url = None
        api_key = None
        is_active = True
        is_embedding = True

    _Cfg.model_type = model_type
    return _Cfg()


class _FakeDb:
    """Minimal Session stand-in for ``get_embeddings_for_config``."""

    def __init__(self, cfg):
        self._cfg = cfg

    def get(self, model, ident):
        return self._cfg
