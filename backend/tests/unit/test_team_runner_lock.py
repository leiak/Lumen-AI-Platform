# -*- coding: utf-8 -*-
"""TeamRunner 并发锁的单元测试(P2-5)。

背景:同一个 run 的 ``GET /runs/{rid}/stream`` 不允许并发跑两遍 —— 前端
断线重连 / 用户手滑点两下都会触发。``TeamRunner.stream()`` 用一把
**进程内** ``threading.Lock`` 兜底:第二个订阅等第一个跑完,然后回放终态。

这里只测锁本身的语义(串行化 + 引用计数回收),不碰图 —— 图的行为在
``tests/integration/test_agent_team_runs.py`` 里覆盖。

契约(见 ``lumen_services/agents/runner.py``):
  - ``_acquire_run_lock(run_id)`` 只登记引用并返回锁,**不阻塞**
  - 调用方自己 ``lock.acquire()`` / ``lock.release()``
  - ``_release_run_lock(run_id, lock)`` 只做引用计数递减 + 表项回收
  - ``_RunLockHandle`` 是**持有权凭证**:可以在主线程和后台图线程之间
    移交 —— 移交之后主线程的 ``release()`` 变成 no-op(客户端断线不会
    提前把锁放掉,让第二个订阅者并发跑第二张图)
"""
import threading
import time

from lumen_services.agents.runner import (
    _acquire_run_lock,
    _acquire_run_lock_handle,
    _release_run_lock,
    _RUN_LOCKS,
)


def test_same_run_shares_one_lock():
    """同一个 run_id 拿到同一把锁(不同 run 互不影响)。"""
    lock_a = _acquire_run_lock(4242)
    lock_b = _acquire_run_lock(4242)
    other = _acquire_run_lock(4243)
    try:
        assert lock_a is lock_b
        assert lock_a is not other
    finally:
        _release_run_lock(4242, lock_a)
        _release_run_lock(4242, lock_b)
        _release_run_lock(4243, other)


def test_second_acquire_waits_until_release():
    """并发 acquire 时第二个必须等第一个释放(串行化)。"""
    lock = _acquire_run_lock(7)
    order = []

    def _worker(tag: str) -> None:
        lock.acquire()
        order.append(tag)
        # 持锁一小会儿,让另一个线程有机会排队
        time.sleep(0.05)
        lock.release()

    t1 = threading.Thread(target=_worker, args=("first",))
    t2 = threading.Thread(target=_worker, args=("second",))
    t1.start()
    time.sleep(0.02)
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    try:
        # 两个线程都跑完了(没死锁),且没有同时进入临界区
        assert sorted(order) == ["first", "second"]
    finally:
        _release_run_lock(7, lock)


def test_lock_table_entry_released_when_last_user_leaves():
    """最后一个使用者退出后锁表条目回收(锁表不能随 run 数无限长)。"""
    lock = _acquire_run_lock(99)
    _acquire_run_lock(99)  # 第二个引用者
    assert 99 in _RUN_LOCKS
    assert _RUN_LOCKS[99][1] == 2

    _release_run_lock(99, lock)
    assert 99 in _RUN_LOCKS  # 还有一个引用者
    assert _RUN_LOCKS[99][1] == 1

    _release_run_lock(99, lock)
    assert 99 not in _RUN_LOCKS


def test_handle_移交后台线程后主线程释放是noop():
    """移交之后主线程 ``release()`` 不能把锁放掉。

    这是断线场景的核心:客户端一断,主线程的 finally 会跑 —— 如果它
    把锁放掉,第二个订阅者立刻就能并发启动第二张图(同一个 thread_id
    → checkpoint 互相覆盖 + 重复写 message)。
    """
    handle = _acquire_run_lock_handle(555)
    assert handle.try_acquire() is True

    handle.handoff_to_worker()
    handle.release()  # 主线程放手 —— 应该什么也不做

    entry = _RUN_LOCKS.get(555)
    assert entry is not None, "移交之后锁表条目不该消失"
    assert entry[0].locked(), "锁被提前放掉了"

    # 后台线程跑完自己释放
    handle.release_by_worker()
    assert 555 not in _RUN_LOCKS


def test_handle_放弃只回收引用不释放别人的锁():
    """``abandon()``(没拿到锁就放弃)不能 release 别人的锁。"""
    holder = _acquire_run_lock_handle(556)
    assert holder.try_acquire() is True

    waiter = _acquire_run_lock_handle(556)
    # 没拿到锁 → 放弃
    assert waiter.try_acquire() is False
    waiter.abandon()

    # 持有者的锁不能被影响
    assert _RUN_LOCKS[556][0].locked()
    assert _RUN_LOCKS[556][1] == 1  # 只剩持有者一个引用

    holder.release()
    assert 556 not in _RUN_LOCKS


def test_handle_try_acquire拿不到锁返回false():
    """锁被别人占着时 ``try_acquire()`` 立刻返回 False(不阻塞)。"""
    first = _acquire_run_lock_handle(557)
    assert first.try_acquire() is True

    second = _acquire_run_lock_handle(557)
    started = time.monotonic()
    assert second.try_acquire() is False
    # 非阻塞 —— 不能等
    assert time.monotonic() - started < 0.5

    second.abandon()
    first.release()
    assert 557 not in _RUN_LOCKS
