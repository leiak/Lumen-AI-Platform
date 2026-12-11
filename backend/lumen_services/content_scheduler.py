"""ContentItem 排期发布调度: scheduled → publishing → published / failed.

复用 ``workflow_scheduler.get_scheduler()`` 的全局 ``AsyncIOScheduler``
(与 workflow_schedules / retention / chat retention 同一个实例),
不另起调度器。

内存 job store 在进程重启时会清空, 所以作业必须能从 DB 重放:
``WorkflowSchedulerService.reload_schedules()`` 末尾会调
``reload_content_publish_jobs()``, 把仍处于 ``scheduled`` 的内容重新挂上。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional, Tuple

from apscheduler.triggers.date import DateTrigger
from sqlalchemy.orm import Session

from lumen_core.database import SessionLocal
from lumen_models.content import ContentItem
from lumen_services import content_service
from lumen_services.workflow_scheduler import get_scheduler

log = logging.getLogger(__name__)

JOB_PREFIX = "content_publish_"

# 到点判定容差: MySQL DATETIME 只到秒, 调度器唤醒也有几十毫秒抖动。
# 小于该容差视为"已到点", 避免作业反复把自己重新挂回去。
_DUE_TOLERANCE = timedelta(seconds=1)


def job_id(content_id: int) -> str:
    return f"{JOB_PREFIX}{content_id}"


def schedule_publish(
    item: ContentItem,
    *,
    scheduler=None,
    now: Optional[datetime] = None,
) -> bool:
    """把一条 ``scheduled`` 内容挂成一次性 DateTrigger 作业。

    返回 True 表示已注册; 返回 False 表示当前状态不需要排期(非 scheduled
    或没有 scheduled_at), 同时会清掉可能残留的旧作业。
    """
    sched = scheduler if scheduler is not None else get_scheduler()
    if item.status != "scheduled" or item.scheduled_at is None:
        cancel_publish(item.id, scheduler=sched)
        return False

    current = now or datetime.now()
    run_date = item.scheduled_at
    if run_date <= current:
        # 已过期(重启重放 / 审批时给的时间刚好过去): 立刻补跑, 不跳过。
        run_date = current + _DUE_TOLERANCE

    sched.add_job(
        run_content_publish_job,
        trigger=DateTrigger(run_date=run_date),
        args=[item.id],
        id=job_id(item.id),
        replace_existing=True,
    )
    log.info("content %s scheduled to publish at %s", item.id, run_date)
    return True


def cancel_publish(content_id: int, *, scheduler=None) -> bool:
    """撤掉内容上的排期作业(不存在时静默返回 False)。"""
    sched = scheduler if scheduler is not None else get_scheduler()
    try:
        if sched.get_job(job_id(content_id)) is not None:
            sched.remove_job(job_id(content_id))
            log.info("content %s publish job cancelled", content_id)
            return True
    except Exception as exc:  # noqa: BLE001
        log.warning("cancel content publish job %s failed: %s", content_id, exc)
    return False


def reload_content_publish_jobs(db: Session, scheduler=None) -> int:
    """从 DB 重放所有待发的 ContentItem 排期(进程重启后调用)。

    只挑 ``status='scheduled'`` 且有 ``scheduled_at`` 的行; 已发布 /
    已取消(draft/review)/ 失败的内容不会被重新挂上。
    """
    sched = scheduler if scheduler is not None else get_scheduler()
    try:
        rows = (
            db.query(ContentItem)
            .filter(
                ContentItem.status == "scheduled",
                ContentItem.scheduled_at.isnot(None),
            )
            .all()
        )
    except Exception as exc:  # noqa: BLE001
        log.error("Failed to load content publish jobs for reload: %s", exc)
        return 0

    count = 0
    for item in rows:
        try:
            if schedule_publish(item, scheduler=sched):
                count += 1
        except Exception as exc:  # noqa: BLE001
            log.error("Failed to reload publish job for content %s: %s", item.id, exc)
    log.info("Reloaded %d content publish job(s) from the database", count)
    return count


async def run_content_publish_job(content_id: int) -> None:
    """到点作业: scheduled → publishing → published / failed。

    在这里(而不是挂作业时)重新校验状态, 保证:
    - 已被撤回/打回(非 scheduled)的内容不会被误发;
    - 同一内容被重复触发(重启重放 + 旧作业)时, 第二次只会看到
      ``published`` / ``publishing`` 而直接跳过。
    """
    db = SessionLocal()
    try:
        item = (
            db.query(ContentItem)
            .filter(ContentItem.id == content_id)
            .first()
        )
        if item is None:
            log.info("content publish %s: item gone, skip", content_id)
            return
        if item.status != "scheduled":
            log.info(
                "content publish %s: status=%s, skip (already handled)",
                content_id, item.status,
            )
            return

        now = datetime.now()
        if item.scheduled_at is not None and item.scheduled_at > now + _DUE_TOLERANCE:
            # 提前触发(时钟漂移 / 重复注册): 重新挂到正确时间, 不提前发。
            log.info(
                "content publish %s: early fire (scheduled_at=%s), reschedule",
                content_id, item.scheduled_at,
            )
            schedule_publish(item)
            return

        content_service.transition(db, item, "publishing", from_status="scheduled")
        try:
            result, error = await _dispatch_publish(db, item)
        except Exception as exc:  # noqa: BLE001
            log.exception("content publish %s dispatch failed", content_id)
            result, error = "failed", str(exc)

        if result == "published":
            try:
                content_service.transition(db, item, "published", from_status="publishing")
            except Exception:  # noqa: BLE001
                # 内容其实已经发出去了, 不能因为状态迁移失败就把它留在
                # publishing —— reload 只捞 scheduled, 卡在 publishing 的内容
                # 永远没人管。这里直接兜底写终态。
                log.exception("content publish %s: transition to published failed", content_id)
                item.status = "published"
                item.published_at = item.published_at or datetime.now()
                db.commit()
            log.info("content publish %s: published", content_id)
        else:
            content_service.transition(
                db, item, "failed",
                from_status="publishing",
                error_message=error or "发布失败",
            )
            log.warning("content publish %s: failed (%s)", content_id, error)
    finally:
        db.close()


async def _dispatch_publish(
    db: Session, item: ContentItem
) -> Tuple[str, Optional[str]]:
    """真正触发发布的出口。返回 ``(结果, 失败原因)``。

    M1 只打通公众号图文这一条链路(article + wx_draft_id + wx_account_id),
    复用既有 ``WxPublishService._run_publish_async`` 的发布流程(上传封面 /
    加草稿 / 群发 / 通知), 不另写一套。视频等其它类型暂时没有可用的发布
    目标, 直接失败并给出可操作原因。
    """
    if not item.wx_draft_id or not item.wx_account_id:
        return "failed", "未绑定公众号草稿或账号, 无法发布"

    from lumen_models.wx_publisher import WxAccount, WxDraft, WxPublishRecord
    from lumen_services.wx_publisher.publish_service import WxPublishService

    draft = (
        db.query(WxDraft)
        .filter(WxDraft.id == item.wx_draft_id, WxDraft.tenant_id == item.tenant_id)
        .first()
    )
    if draft is None:
        return "failed", "关联的公众号草稿不存在"
    if draft.status in ("publishing", "published"):
        return "failed", f"公众号草稿已处于 {draft.status} 状态, 未重复发布"

    account = (
        db.query(WxAccount)
        .filter(WxAccount.id == item.wx_account_id, WxAccount.tenant_id == item.tenant_id)
        .first()
    )
    if account is None:
        return "failed", "关联的公众号账号不存在"
    if not account.is_active:
        return "failed", "关联的公众号账号已停用"

    # ContentItem 自己就是这条内容的排期事实来源。wx 发布链路里
    # ``draft.scheduled_at`` 非空会只加草稿不群发(停在 uploaded), 所以
    # 交给它之前必须清掉, 否则内容永远发不出去。只影响被 ContentItem
    # 引用的草稿, 既有 wx 发布接口的行为不变。
    draft.scheduled_at = None

    record = WxPublishRecord(
        tenant_id=item.tenant_id,
        draft_id=draft.id,
        account_id=account.id,
        user_id=item.user_id,
        status="queued",
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    item.wx_publish_id = record.id
    db.commit()

    # 作业本身跑在 AsyncIOScheduler 的事件循环里, 不能走 asyncio.run 的
    # module-level ``_run_publish``, 直接 await 核心协程。
    service = WxPublishService(db=None, current_user=None)  # type: ignore[arg-type]
    await service._run_publish_async(record.id)

    # _run_publish_async 自己开关 session, 这里重开一个读最终状态。
    check_db = SessionLocal()
    try:
        saved = (
            check_db.query(WxPublishRecord)
            .filter(WxPublishRecord.id == record.id)
            .first()
        )
        status = saved.status if saved is not None else None
        if status == "success":
            return "published", None
        if saved is not None and saved.error_message:
            return "failed", saved.error_message
        return "failed", f"发布未完成(status={status})"
    finally:
        check_db.close()
