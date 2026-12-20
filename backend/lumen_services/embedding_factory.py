"""Embedding factory keyed by ModelConfig.id.

The factory caches one ``Embeddings`` instance per model config id so
the embedder (typically an HTTP client to a remote provider) isn't
re-initialized on every chunk. Cache is per-process; multi-worker
deployments each maintain their own cache, which is fine because the
embedder construction itself is cheap and the actual network call
happens lazily on first use.

Cache invalidation:
- ``PUT /models/{id}`` that touches ``model_name`` / ``base_url`` /
  ``api_key`` / ``is_active`` / ``is_embedding`` calls
  ``invalidate_cache(id)``.
- ``DELETE /models/{id}`` calls ``invalidate_cache(id)``.
- On startup the cache is empty, so any config-changes-since-last-run
  are picked up on first use.
"""
from __future__ import annotations

import inspect
import logging
from functools import lru_cache
from typing import Any, Dict, Optional, Tuple

import httpx
from langchain_core.embeddings import Embeddings
from pydantic import SecretStr
from sqlalchemy.orm import Session

from lumen_core.config import settings
from lumen_core.httpx_bypass import bypass_proxy_client_kwargs
from lumen_core.ollama_endpoint import resolve_ollama_base_url
from lumen_models.model_config import ModelConfig
from lumen_services.embedding_logging import LoggingEmbeddings

# Imported at module level so test code can ``patch`` them
# (e.g. ``patch("lumen_services.embedding_factory.OllamaEmbeddings")``).
# Both are cheap to import; the actual network calls happen lazily
# inside ``embed_query``.
from langchain_ollama import OllamaEmbeddings
from langchain_openai import OpenAIEmbeddings

logger = logging.getLogger(__name__)


# model_config_id -> (Embeddings, embedding_dim)
# After M27 the cached object is a ``LoggingEmbeddings`` proxy — the
# proxy delegates to the inner Embeddings instance and only adds
# observability when an ``EmbeddingCallContext`` is set on the
# ContextVar (transparent fall-through otherwise).
_cache: Dict[int, Tuple[Embeddings, int]] = {}


# Providers that can produce embeddings. The factory raises
# ValueError for anything else so an admin who sets
# ``is_embedding=True`` on a non-supported provider gets a clear
# failure at the call site rather than a confusing 502 from the
# remote service.
SUPPORTED_EMBEDDING_PROVIDERS = {"ollama", "openai"}


@lru_cache(maxsize=1)
def _ollama_keep_alive_kind() -> str:
    """当前装的 langchain-ollama 的 ``keep_alive`` 参数形态。

    返回值:

    - ``"none"`` —— 老版本根本没有这个参数(0.2.x);
    - ``"int"`` —— 参数是**秒数**(langchain-ollama 1.0 的
      ``keep_alive: int | None``);
    - ``"str"`` —— 参数是 Ollama 原生写法(``"30m"`` / ``"2h"`` / ``"-1"``)。

    ⚠️ 必须探**类型**,不能只看参数在不在:1.0 的签名里有
    ``keep_alive``,但类型是 int —— 直接塞 ``"30m"`` 会被 pydantic
    拒掉(``Input should be a valid integer``),embedding 直接构造失败,
    知识库检索全线报错(2026-12-20 部署后第一次实测就踩到了)。

    探一次就够(进程内不变),所以用 ``lru_cache``。
    """
    try:
        params = inspect.signature(OllamaEmbeddings).parameters
        param = params.get("keep_alive")
    except (TypeError, ValueError, AttributeError):  # pragma: no cover - 签名探不到
        return "none"
    if param is None:
        return "none"
    annotation = str(param.annotation)
    if "int" in annotation:
        return "int"
    if "str" in annotation:
        return "str"
    return "none"


def _parse_keep_alive_seconds(value: str) -> Optional[int]:
    """把 keep_alive 写法解析成秒数。

    支持 ``"30m"`` / ``"2h"`` / ``"90s"`` / ``"600"`` / ``"-1"``。
    ``"-1"`` 在 Ollama 里表示「永不卸载」,原样保留。
    """
    text = value.strip().lower()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    multipliers = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    unit = text[-1]
    if unit not in multipliers:
        return None
    try:
        amount = float(text[:-1])
    except ValueError:
        return None
    return int(amount * multipliers[unit])


def ollama_embed_extra_kwargs() -> Dict[str, Any]:
    """OllamaEmbeddings 的额外 kwargs(按版本能力 + 参数类型给)。

    为什么要保活:2026-12-19 事故里,Ollama 默认 ``OLLAMA_KEEP_ALIVE=5m``
    会把 embedding 模型在空闲 5 分钟后卸载,下次调用要重新加载 ——
    本机实测冷加载 **33~43 秒**(热的时候 0.8~2 秒)。知识库检索的
    超时是 30 秒,于是「冷启动后的第一个提问」必然超时 → 上下文被静默
    丢空 → 模型在零资料的情况下胡编。

    2026-12-20 实测补充:装了 langchain-ollama 1.0.0 的机器上
    ``keep_alive`` 是 **int(秒)**,不是 Ollama 原生的 ``"30m"`` 字符串。
    所以这里按探测到的类型转换 —— 传错类型 pydantic 会直接拒掉,
    embedding 构造失败,知识库检索全线报错。
    """
    keep_alive = (settings.OLLAMA_EMBED_KEEP_ALIVE or "").strip()
    if not keep_alive:
        return {}
    kind = _ollama_keep_alive_kind()
    if kind == "none":
        # 老版本没有这个参数 —— 静默忽略,不要让 embedding 全挂。
        logger.warning(
            "[embedding_factory] 当前 langchain-ollama 不支持 keep_alive,"
            "embedding 模型会按 Ollama 默认的 5 分钟保活策略被卸载 "
            "(冷加载 30~40 秒,可能触发 KB 检索超时)。建议升级 "
            "langchain-ollama 到 1.x。"
        )
        return {}
    if kind == "int":
        seconds = _parse_keep_alive_seconds(keep_alive)
        if seconds is None:
            logger.warning(
                "[embedding_factory] keep_alive=%r 解析不成秒数,本次不传该参数",
                keep_alive,
            )
            return {}
        return {"keep_alive": seconds}
    return {"keep_alive": keep_alive}


def get_embeddings_for_config(
    model_config_id: int, db: Session
) -> Tuple[Embeddings, int]:
    """Return ``(embeddings, dim)`` for the given ModelConfig.

    The result is cached per ``model_config_id`` for the lifetime of
    this process.
    """
    cached = _cache.get(model_config_id)
    if cached is not None:
        return cached

    cfg = db.get(ModelConfig, model_config_id)
    if cfg is None:
        raise ValueError(f"ModelConfig {model_config_id} not found")
    if not cfg.is_active:
        raise ValueError(f"ModelConfig {model_config_id} is disabled")
    if not cfg.is_embedding:
        raise ValueError(
            f"ModelConfig {model_config_id} is not marked is_embedding=True"
        )
    if cfg.model_type not in SUPPORTED_EMBEDDING_PROVIDERS:
        raise ValueError(
            f"Embedding not supported for provider '{cfg.model_type}'. "
            f"Supported: {sorted(SUPPORTED_EMBEDDING_PROVIDERS)}"
        )

    if cfg.model_type == "ollama":
        # 跟 model_loader.create_chat_model 同款 httpx proxy bypass:
        # 本机 Windows registry proxy(127.0.0.1:10793 之类)对 localhost:11434
        # 返回 502,httpx 默认 trust_env=True 读 registry 后会走代理。
        # 注入 {"proxy": None, "trust_env": False} 直连。详见
        # lumen_core/httpx_bypass.py 顶部 incident timeline。
        #
        # 地址解析走 ``lumen_core.ollama_endpoint.resolve_ollama_base_url``
        # —— 与 chat 路径**同一个函数**:行里留空 → 回退
        # ``settings.OLLAMA_API_BASE``(容器里是 http://ollama:11434)。
        emb: Embeddings = OllamaEmbeddings(
            model=str(cfg.model_name),
            base_url=resolve_ollama_base_url(cfg.base_url),
            client_kwargs=bypass_proxy_client_kwargs(),
            # 让 embedding 模型在 Ollama 里常驻(默认 5 分钟就被卸载,
            # 冷加载 30~40 秒会撞穿 KB 检索的超时)。详见
            # ``ollama_embed_extra_kwargs`` 的说明。
            **ollama_embed_extra_kwargs(),
        )
    elif cfg.model_type == "openai":
        # 跟 model_loader create_chat_model 走同一个 bypass:openai SDK
        # 用 sync httpx Client 走 embed_query / aembed_query,async httpx
        # AsyncClient 走 aembed_query / aembed_documents。两个都得设,
        # 漏一个留半个 bug。httpx 走顶部 import,test code 可以 patch。
        _bypass = bypass_proxy_client_kwargs()
        # ``api_key`` / ``base_url`` 是 ``openai_api_key`` /
        # ``openai_api_base`` 的 **alias** —— 运行时 pydantic 认,
        # 但类型检查器只认字段名,所以这里要 ignore 一下。
        emb = OpenAIEmbeddings(  # type: ignore[call-arg]
            model=str(cfg.model_name),
            # OpenAIEmbeddings wants SecretStr | None; wrap the plain
            # string from the DB column so mypy is happy and the
            # secret is never accidentally logged.
            api_key=SecretStr(str(cfg.api_key)) if cfg.api_key else None,
            base_url=str(cfg.base_url) if cfg.base_url else None,
            http_client=httpx.Client(**_bypass),
            http_async_client=httpx.AsyncClient(**_bypass),
        )
    else:  # pragma: no cover — guarded by SUPPORTED check above
        raise ValueError(f"Unhandled provider '{cfg.model_type}'")

    # M27: wrap with LoggingEmbeddings proxy BEFORE the dim-probe so the
    # probe itself gets logged (with ``extra.is_dim_probe=True``). The
    # proxy is transparent when no EmbeddingCallContext is set, so the
    # cold-start probe in a request context goes through observability
    # while the same probe at uvicorn startup (no context) does not.
    emb = LoggingEmbeddings(  # type: ignore[assignment]
        emb,
        model_type=str(cfg.model_type),
        model_name=str(cfg.model_name),
        model_config_id=int(cfg.id),  # type: ignore[arg-type]
    )

    # Probe the dim with a throwaway string. The Ollama endpoint
    # sometimes silently returns fewer dims than expected for
    # custom-tuned models, so we trust the probe over the model's
    # documented dim.
    probe = emb.embed_query("dim-probe")
    dim = len(probe)

    _cache[model_config_id] = (emb, dim)
    return emb, dim


def invalidate_cache(model_config_id: Optional[int] = None) -> None:
    """Drop the cache entry for one id, or clear the whole cache.

    Called from the models API whenever a config is updated or
    soft-deleted, so the next ``get_embeddings_for_config`` rebuilds
    the instance with the latest fields.
    """
    if model_config_id is None:
        _cache.clear()
    else:
        _cache.pop(model_config_id, None)
