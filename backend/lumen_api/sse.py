"""SSE 响应的公共头 —— 反缓冲 + 禁缓存。

**为什么必须有这些头**:``StreamingResponse(generate(),
media_type="text/event-stream")`` 只设了 media type。经过 nginx / 某些
网关时,事件帧会被**缓冲** —— 前端看不到"节点一完成就出一帧"的流式
效果,只在整个 run 结束时一次性收到(用户体感就是"转圈半天然后突然
出结果");浏览器也可能把响应缓存下来。

三个头一起给:

- ``Cache-Control: no-cache`` —— 浏览器 / 中间层不许缓存响应;
- ``X-Accel-Buffering: no`` —— nginx 反向代理不缓冲(项目部署在 nginx
  后面,这是最常见的一层);
- ``Connection: keep-alive`` —— 长连接别被中间层掐断。

**所有 SSE 端点都要用**:少一个端点漏加,那个端点的流式效果就退回
"最后一次性收到"。这是 2026-12-18 评审(低-3)统一收口的原因。

用法::

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )
"""
from __future__ import annotations

from typing import Dict

SSE_HEADERS: Dict[str, str] = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}
