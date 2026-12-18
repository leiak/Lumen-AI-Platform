"""Ollama endpoint resolution — 单一真相源。

**为什么需要这个模块**(2026-12-18)

Ollama 的地址是**部署环境耦合**的:

- host 上跑 uvicorn → ``http://localhost:11434``
- docker compose 容器内 → ``http://ollama:11434``(容器 DNS alias)

但 ``model_configs.base_url`` 是**每行一份**的配置。一份库里既有 host
进程在跑、又有 celery 容器在跑 —— 按行存地址,存哪边都不对。

正确契约:**行里留空(NULL)→ 由 env 决定**。env 变量是
``OLLAMA_API_BASE``:

- host 进程读 ``backend/.env``(没有这一项就用 ``config.py`` 的默认值
  ``http://localhost:11434``);
- 容器读 ``backend/.env.docker``(注入 ``http://ollama:11434``),
  并且 compose 的 ``environment:`` 段也显式钉死同一个值。

2026-09-14 的 incident(commit ``5c96528``)就栽在这儿:seed 脚本把
``nomic-embed-text`` 的 base_url 写死成 ``http://localhost:11434``,
docker compose 起的 celery worker 容器内 ``localhost`` 不是 ollama →
KB 上传后 embed 阶段全量 ``ConnectionError``,19 个 chunk 全 failed。

**本模块把「怎么算出最终地址」收敛成一个函数**,chat 路径
(``model_loader.create_chat_model``)和 embedding 路径
(``embedding_factory``)都调它 —— 之前两条路径各算各的:

- embedding 路径:``cfg.base_url`` 为空 → 回退 ``settings.OLLAMA_API_BASE``;
- chat 路径:**直接透传**,``base_url=None`` 时由 langchain_ollama 用它
  自己硬编码的 ``http://localhost:11434`` —— **完全无视 env**。

同一个 bug 的两个入口。容器里 chat 走 localhost 必然连不上。
"""
from __future__ import annotations

import socket
from typing import Optional

from lumen_core.config import settings

#: 遗留 seed 写死过的 base_url 字面量。
#:
#: 这些值在 **host 直连**下是对的,但在 docker 容器内是错的
#: (容器里的 localhost 不是 ollama)。它们不是「用户配的地址」,
#: 是老 seed 脚本留下的垃圾 —— 启动迁移
#: ``ensure_ollama_base_urls_env_driven`` 会把命中这些字面量的行
#: 置回 NULL,让 env 重新接管。
LEGACY_SEED_BASE_URLS: tuple[str, ...] = (
    "http://localhost:11434",
    "http://127.0.0.1:11434",
)

#: 兜底默认值 —— ``settings.OLLAMA_API_BASE`` 被设成空串时的最后一档。
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"


def _env_base_url() -> str:
    """env 里配的 Ollama 地址(``OLLAMA_API_BASE``)。"""
    value = (settings.OLLAMA_API_BASE or "").strip()
    return value or DEFAULT_OLLAMA_BASE_URL


def _rewrite_unreachable_host_docker_internal(url: str) -> str:
    """``host.docker.internal`` 探测不到时换成 ``localhost``。

    背景:admin 在后台填的地址可能带 ``host.docker.internal``
    (容器能解析,host 进程解析不了或连不上)。host 上跑 uvicorn 时要
    换成本机的 localhost,否则 chat 路径连不上。

    探测是**有副作用**的(一次 1 秒超时的 socket 连接),所以只在
    地址里真的出现 ``host.docker.internal`` 时才做。
    """
    if "host.docker.internal" not in url:
        return url
    try:
        sock = socket.create_connection(("host.docker.internal", 11434), timeout=1)
        sock.close()
    except (socket.error, OSError):
        # 探测不到 → 用本机的 ollama
        return url.replace("host.docker.internal", "localhost")
    return url


def resolve_ollama_base_url(configured: Optional[str]) -> str:
    """算出 Ollama 的最终地址。

    规则(按顺序):

    1. ``configured`` 非空 → 用它;
    2. ``configured`` 为空 / NULL / 纯空白 → 用 ``settings.OLLAMA_API_BASE``;
    3. 地址里带 ``host.docker.internal`` 且本机探测不到 → 换 ``localhost``;
    4. 去掉尾部斜杠(``ChatOllama`` / ``OllamaEmbeddings`` 都会拿它
       拼 ``/api/embeddings``,留着斜杠会拼出双斜杠)。

    Args:
        configured: ``model_configs.base_url`` 的值 —— 可能是 ``None``。

    Returns:
        一个可直接交给客户端的绝对 URL。
    """
    raw = (configured or "").strip()
    if not raw:
        raw = _env_base_url()
    raw = _rewrite_unreachable_host_docker_internal(raw)
    # 只砍尾部斜杠,不动 "http://" 里的那两斜杠
    if len(raw) > len("http://") and raw.endswith("/"):
        raw = raw.rstrip("/")
    return raw
