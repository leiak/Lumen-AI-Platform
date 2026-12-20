"""Regression tests for the Ollama embedding keep-alive capability probe.

**事故(2026-12-19)**:Ollama 默认 ``OLLAMA_KEEP_ALIVE=5m`` —— embedding
模型空闲 5 分钟就被卸载,下次调用要重新加载。本机实测**冷加载 33~43 秒**
(热的时候 0.8~2 秒)。知识库检索的超时是 30 秒,于是「冷启动后的第一个
提问」必然超时 → 上下文被静默丢空 → 模型在零资料的情况下胡编。

修法:embedding 调用带 ``keep_alive``,让模型常驻。

但 ``keep_alive`` 是 langchain-ollama **1.0** 才加的构造参数 ——
老版本(0.2.x)直接传会 TypeError,整个 embedding 全挂。所以要先探一次
当前装的版本到底支不支持,再决定传不传。
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest


class TestKeepAliveCapabilityProbe:
    def test_supported_when_signature_has_keep_alive(self):
        from lumen_services import embedding_factory

        embedding_factory._ollama_supports_keep_alive.cache_clear()
        with patch.object(
            embedding_factory,
            "_ollama_supports_keep_alive",
            return_value=True,
        ):
            kwargs = embedding_factory.ollama_embed_extra_kwargs()
        assert kwargs == {"keep_alive": embedding_factory.settings.OLLAMA_EMBED_KEEP_ALIVE}

    def test_unsupported_version_returns_empty_kwargs(self):
        """老版本没有 keep_alive → 静默忽略,不能让 embedding 全挂。"""
        from lumen_services import embedding_factory

        with patch.object(
            embedding_factory,
            "_ollama_supports_keep_alive",
            return_value=False,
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

    def test_probe_result_is_cached(self):
        """探针只探一次(lru_cache)—— 签名不会在进程内变。"""
        from lumen_services import embedding_factory

        embedding_factory._ollama_supports_keep_alive.cache_clear()
        calls = []

        def _fake_signature(obj):
            calls.append(obj)
            return SimpleNamespace(parameters={"keep_alive": None})

        with patch.object(
            embedding_factory.inspect, "signature", _fake_signature
        ):
            first = embedding_factory._ollama_supports_keep_alive()
            second = embedding_factory._ollama_supports_keep_alive()
        assert first is True and second is True
        assert len(calls) == 1
        embedding_factory._ollama_supports_keep_alive.cache_clear()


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
             patch.object(embedding_factory, "_ollama_supports_keep_alive", return_value=True), \
             patch.object(embedding_factory, "LoggingEmbeddings", lambda emb, **kw: emb):
            cfg = _fake_model_config(model_type="ollama")
            emb, dim = embedding_factory.get_embeddings_for_config(1, _FakeDb(cfg))
        embedding_factory.invalidate_cache()

        assert "keep_alive" in captured
        assert captured["keep_alive"] == embedding_factory.settings.OLLAMA_EMBED_KEEP_ALIVE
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
