"""Ollama 地址解析的契约测试。

**背景**:Ollama 的地址是部署环境耦合的(host 直连 vs docker 容器内
走 DNS alias),而 ``model_configs.base_url`` 是每行一份的配置。契约是
**行里留空 → env 决定**。

2026-09-14 的 incident(``5c96528``)就是 seed 脚本把 base_url 写死成
``http://localhost:11434`` 导致的:host 上没事,容器里的 celery worker
连不上 ollama,KB 上传后 embed 阶段 19 个 chunk 全 failed。

2026-12-18 修的是**另一半**:chat 路径(``model_loader``)压根不看 env,
``base_url=None`` 时由 langchain_ollama 用它自己硬编码的
``http://localhost:11434``;embedding 路径早就回退 env 了。两条路不一致
= 同一个 bug 的两个入口。现在两条路都走
``lumen_core.ollama_endpoint.resolve_ollama_base_url``。

这些测试锁三件事:
1. 解析函数的语义(NULL / 空串 / 显式值 / 尾斜杠 / host.docker.internal);
2. **chat 路径真的走 env**(把 ``OLLAMA_API_BASE`` 改成非默认值,断言
   ChatOllama 拿到的是它 —— 而不是 langchain 的硬编码默认值);
3. embedding 路径跟 chat 路径算出**同一个**地址。
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from lumen_core.ollama_endpoint import (
    DEFAULT_OLLAMA_BASE_URL,
    LEGACY_SEED_BASE_URLS,
    resolve_ollama_base_url,
)


# ---------------------------------------------------------------------------
# 解析函数
# ---------------------------------------------------------------------------


class TestResolve:
    def test_null_falls_back_to_env(self):
        with patch("lumen_core.ollama_endpoint.settings") as fake:
            fake.OLLAMA_API_BASE = "http://ollama:11434"
            assert resolve_ollama_base_url(None) == "http://ollama:11434"

    def test_empty_string_falls_back_to_env(self):
        """admin 在后台误填成空串 —— 跟 NULL 等价。"""
        with patch("lumen_core.ollama_endpoint.settings") as fake:
            fake.OLLAMA_API_BASE = "http://ollama:11434"
            assert resolve_ollama_base_url("") == "http://ollama:11434"

    def test_whitespace_only_falls_back_to_env(self):
        with patch("lumen_core.ollama_endpoint.settings") as fake:
            fake.OLLAMA_API_BASE = "http://ollama:11434"
            assert resolve_ollama_base_url("   ") == "http://ollama:11434"

    def test_explicit_value_wins(self):
        with patch("lumen_core.ollama_endpoint.settings") as fake:
            fake.OLLAMA_API_BASE = "http://ollama:11434"
            assert (
                resolve_ollama_base_url("http://192.168.1.10:11434")
                == "http://192.168.1.10:11434"
            )

    def test_empty_env_falls_back_to_default(self):
        """``OLLAMA_API_BASE`` 被设成空串 → 最后一档是 localhost 默认值。"""
        with patch("lumen_core.ollama_endpoint.settings") as fake:
            fake.OLLAMA_API_BASE = ""
            assert resolve_ollama_base_url(None) == DEFAULT_OLLAMA_BASE_URL

    def test_trailing_slash_is_stripped(self):
        """客户端会拼 ``/api/embeddings`` —— 留着尾斜杠会拼出双斜杠。"""
        assert (
            resolve_ollama_base_url("http://ollama:11434/")
            == "http://ollama:11434"
        )

    def test_explicit_value_is_stripped_too(self):
        assert (
            resolve_ollama_base_url("http://192.168.1.10:11434/")
            == "http://192.168.1.10:11434"
        )

    def test_scheme_slashes_are_preserved(self):
        """``http://`` 本身不能被 rstrip 吃成 ``http:``。"""
        assert resolve_ollama_base_url("http://") == "http://"


class TestHostDockerInternal:
    """``host.docker.internal`` 只在容器里能解析 —— host 上要换 localhost。"""

    def test_rewritten_to_localhost_when_unreachable(self):
        with patch(
            "lumen_core.ollama_endpoint.socket.create_connection",
            side_effect=OSError("no route"),
        ):
            assert (
                resolve_ollama_base_url("http://host.docker.internal:11434")
                == "http://localhost:11434"
            )

    def test_kept_when_reachable(self):
        with patch(
            "lumen_core.ollama_endpoint.socket.create_connection"
        ) as mock_conn:
            mock_conn.return_value.close.return_value = None
            assert (
                resolve_ollama_base_url("http://host.docker.internal:11434")
                == "http://host.docker.internal:11434"
            )

    def test_no_probe_when_url_has_no_host_docker_internal(self):
        """探测是一次真实的 socket 连接 —— 地址不含该主机名时不该发生。"""
        with patch(
            "lumen_core.ollama_endpoint.socket.create_connection"
        ) as mock_conn:
            resolve_ollama_base_url("http://ollama:11434")
            mock_conn.assert_not_called()


class TestLegacySeedUrls:
    def test_legacy_list_covers_localhost_and_loopback(self):
        """遗留 seed 字面量 —— 启动迁移按这份清单归零。"""
        assert "http://localhost:11434" in LEGACY_SEED_BASE_URLS
        assert "http://127.0.0.1:11434" in LEGACY_SEED_BASE_URLS


# ---------------------------------------------------------------------------
# chat 路径:真的走 env
# ---------------------------------------------------------------------------


class TestChatPathUsesEnv:
    """``create_chat_model`` 的 ollama 分支必须用解析后的地址。

    这条是 2026-12-18 修的核心 —— 之前它直接透传 ``base_url``,
    NULL 时落到 langchain_ollama 自己硬编码的 ``http://localhost:11434``,
    **完全无视 env**。
    """

    def _inner(self, **kwargs):
        from lumen_services.model_loader import create_chat_model

        llm = create_chat_model(
            model_type="ollama",
            model_name="qwen2.5:0.5b",
            api_key="ollama",
            **kwargs,
        )
        return llm._inner

    def test_null_base_url_resolves_to_env(self):
        with patch("lumen_core.ollama_endpoint.settings") as fake:
            fake.OLLAMA_API_BASE = "http://ollama:11434"
            inner = self._inner(base_url=None)
        assert inner.base_url == "http://ollama:11434"

    def test_explicit_base_url_is_used(self):
        inner = self._inner(base_url="http://192.168.1.10:11434")
        assert inner.base_url == "http://192.168.1.10:11434"

    def test_chat_and_embedding_paths_agree(self):
        """两条路径算出同一个地址 —— 同一 bug 不再有两个入口。"""
        from lumen_core.ollama_endpoint import resolve_ollama_base_url

        with patch("lumen_core.ollama_endpoint.settings") as fake:
            fake.OLLAMA_API_BASE = "http://ollama:11434"
            inner = self._inner(base_url=None)
            expected = resolve_ollama_base_url(None)
        assert inner.base_url == expected == "http://ollama:11434"


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
