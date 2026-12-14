from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import Any, Dict, List
from lumen_core.database import get_db
from lumen_api.v1.auth import get_current_user
from lumen_models.user import User
from lumen_models.skill import Skill
from lumen_models.skill_version import SkillVersion
from lumen_models.skill_dependency import SkillDependency
from lumen_schemas.skill import (
    SkillCreate,
    SkillUpdate,
    SkillResponse,
    SkillVersionResponse,
    SkillDependencyResponse,
    SkillDependencyCreate,
    SkillRollbackRequest,
)
from lumen_schemas.common import SingleResponse, PaginatedResponse
from lumen_services.skill_script_executor import SkillScriptExecutor
from lumen_services.skill_versions import (
    advance_skill_version,
    list_versions,
    rollback_skill,
    snapshot_skill_version,
    SkillVersionNotFound,
)
from lumen_services.skill_dependencies import (
    SkillDependencyCycle,
    declare_dependency,
    list_dependencies,
    remove_dependency,
    repin_dependency,
)

router = APIRouter(prefix="/skills", tags=["skills"])

#: 内容相关的字段 —— 这几个变了才算"技能内容变更",才需要写版本历史。
VERSIONED_FIELDS = ("name", "description", "category", "content")


def _get_visible_skill(
    db: Session, skill_id: int, current_user: User
) -> Skill:
    """取一个当前用户可见的技能(内置技能全平台可见,否则限本租户)。"""
    skill = db.query(Skill).filter(
        Skill.id == skill_id,
        Skill.is_builtin.is_(True) | (Skill.tenant_id == current_user.tenant_id)
    ).first()
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    return skill


def _assert_can_write(skill: Skill, current_user: User) -> None:
    """非内置技能只准本租户改;内置技能只准超管改。"""
    if skill.is_builtin and not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Cannot modify builtin skills")
    if not skill.is_builtin and skill.tenant_id != current_user.tenant_id:
        raise HTTPException(
            status_code=403, detail="Cannot modify another tenant's skill"
        )

@router.get("/", response_model=PaginatedResponse[SkillResponse])
async def list_skills(
    category: str | None = None,
    page: int = 1,
    page_size: int = 20,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # builtin 技能（tenant_id=NULL）平台可见；自定义技能租户可见
    query = db.query(Skill).filter(
        Skill.is_active.is_(True),
        (Skill.is_builtin.is_(True)) | (Skill.tenant_id == current_user.tenant_id)
    )

    if category:
        query = query.filter(Skill.category == category)

    total = query.count()
    skills = query.offset((page - 1) * page_size).limit(page_size).all()

    return PaginatedResponse(
        data=skills,
        total=total,
        page=page,
        page_size=page_size
    )

@router.post("/", response_model=SingleResponse[SkillResponse])
async def create_skill(
    data: SkillCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    skill = Skill(**data.model_dump(), tenant_id=current_user.tenant_id)
    db.add(skill)
    db.flush()
    # P2-4: 给初始版本留一条历史快照 —— 否则第一次改动之后,旧内容就找不回来了。
    snapshot_skill_version(
        db, skill, change_note="创建技能", created_by=current_user.id
    )
    db.commit()
    db.refresh(skill)
    return SingleResponse(data=skill)

@router.get("/{skill_id}", response_model=SingleResponse[SkillResponse])
async def get_skill(
    skill_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    skill = db.query(Skill).filter(
        Skill.id == skill_id,
        (Skill.is_builtin.is_(True)) | (Skill.tenant_id == current_user.tenant_id)
    ).first()
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    return SingleResponse(data=skill)

@router.put("/{skill_id}", response_model=SingleResponse[SkillResponse])
async def update_skill(
    skill_id: int,
    data: SkillUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    skill = db.query(Skill).filter(
        Skill.id == skill_id,
        (Skill.is_builtin.is_(True)) | (Skill.tenant_id == current_user.tenant_id)
    ).first()
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")

    if skill.is_builtin and not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Cannot modify builtin skills")

    # 非内置技能且不属于当前租户，拒绝修改
    if not skill.is_builtin and skill.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Cannot modify another tenant's skill")

    updates = data.model_dump(exclude_unset=True)
    # P2-4: 内容变了才算一次"版本变更" —— 先拍旧内容的快照,再改,
    # 最后推进版本号。先拍后改,反过来会把新内容记成旧版本。
    content_changed = any(
        key in VERSIONED_FIELDS
        and getattr(skill, key, None) != value
        for key, value in updates.items()
    )
    if content_changed:
        snapshot_skill_version(
            db, skill, change_note="更新前快照", created_by=current_user.id
        )

    for key, value in updates.items():
        setattr(skill, key, value)

    if content_changed:
        advance_skill_version(
            db, skill, change_note="手动编辑", created_by=current_user.id
        )

    db.commit()
    db.refresh(skill)
    return SingleResponse(data=skill)

@router.delete("/{skill_id}")
async def delete_skill(
    skill_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    skill = db.query(Skill).filter(
        Skill.id == skill_id,
        (Skill.is_builtin.is_(True)) | (Skill.tenant_id == current_user.tenant_id)
    ).first()
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")

    if skill.is_builtin:
        raise HTTPException(status_code=403, detail="Cannot delete builtin skills")

    # 非内置技能且不属于当前租户，拒绝删除
    if not skill.is_builtin and skill.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Cannot delete another tenant's skill")

    # P2-4: 版本历史和依赖边都 FK 指向 skills.id —— 技能没了,这些行也得
    # 跟着没(否则删除会撞 FK 约束 1451)。历史随技能一起走。
    db.query(SkillVersion).filter(
        SkillVersion.skill_id == skill.id
    ).delete(synchronize_session=False)
    db.query(SkillDependency).filter(
        SkillDependency.skill_id == skill.id
    ).delete(synchronize_session=False)
    db.query(SkillDependency).filter(
        SkillDependency.depends_on_skill_id == skill.id
    ).delete(synchronize_session=False)

    db.delete(skill)
    db.commit()
    return SingleResponse(message="Skill deleted")


@router.post("/{skill_id}/run")
async def run_skill(
    skill_id: int,
    params: Dict[str, Any] = {},
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Execute a script-type skill and return the result.

    Only skill.type == "script" is supported. Prompt-type skills
    should be invoked through the chat flow instead.
    """
    skill = db.query(Skill).filter(
        Skill.id == skill_id,
        (Skill.is_builtin.is_(True)) | (Skill.tenant_id == current_user.tenant_id)
    ).first()
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")

    if skill.type != "script":
        raise HTTPException(status_code=400, detail=f"Skill type '{skill.type}' is not executable via /run. Use 'chat' for prompt-type skills.")

    if not skill.content:
        raise HTTPException(status_code=400, detail="Skill content is empty")

    result = SkillScriptExecutor().execute(skill.content, params)
    return SingleResponse(data=result.to_dict())


# ---------------------------------------------------------------------------
# P2-4: 技能版本化 + 依赖边
# ---------------------------------------------------------------------------


@router.get(
    "/{skill_id}/versions",
    response_model=SingleResponse[List[SkillVersionResponse]],
)
async def list_skill_versions(
    skill_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """列出一个技能的历史版本(新 → 旧)。

    每行是一个**内容快照** —— 回滚就是把某一行拷回去。历史只增不删。
    """
    skill = _get_visible_skill(db, skill_id, current_user)
    versions = list_versions(db, skill.id)
    return SingleResponse(data=versions)


@router.post("/{skill_id}/rollback", response_model=SingleResponse[SkillResponse])
async def rollback_skill_version(
    skill_id: int,
    data: SkillRollbackRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """回滚到某个历史版本。

    **历史不删** —— 正文取自目标版本,但写成**新版本**(当前版本号 +1),
    所以"谁在什么时候退回了哪一版"永远查得到。
    """
    skill = _get_visible_skill(db, skill_id, current_user)
    _assert_can_write(skill, current_user)
    try:
        rollback_skill(
            db,
            skill,
            data.version,
            created_by=current_user.id,
            note=data.note,
        )
    except SkillVersionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    db.commit()
    db.refresh(skill)
    return SingleResponse(data=skill)


@router.get(
    "/{skill_id}/dependencies",
    response_model=SingleResponse[List[SkillDependencyResponse]],
)
async def list_skill_dependencies(
    skill_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """列出一个技能**依赖的**前置技能(含钉子陈旧标记)。

    ``stale=true`` 表示前置技能升过版,而本技能还钉在旧版本上 ——
    课程精神是**不自动重钉**,所以这里只报出来,由人决定要不要重钉。
    """
    skill = _get_visible_skill(db, skill_id, current_user)
    views = list_dependencies(db, skill.id)
    return SingleResponse(
        data=[
            SkillDependencyResponse(
                skill_id=v.skill_id,
                depends_on_skill_id=v.depends_on_skill_id,
                pinned_version=v.pinned_version,
                current_version=v.current_version,
                stale=v.stale,
            )
            for v in views
        ]
    )


@router.post(
    "/{skill_id}/dependencies",
    response_model=SingleResponse[SkillDependencyResponse],
)
async def declare_skill_dependency(
    skill_id: int,
    data: SkillDependencyCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """声明依赖:本技能依赖 ``depends_on_skill_id``(注入时它排前面)。

    声明时会**钉住**前置技能当时的版本 —— 前置后来升版不会**静默**
    改变本技能,只会让钉子变陈旧(可查、可显式重钉)。
    """
    skill = _get_visible_skill(db, skill_id, current_user)
    _assert_can_write(skill, current_user)
    dep_skill = _get_visible_skill(db, data.depends_on_skill_id, current_user)
    try:
        declare_dependency(
            db,
            skill.id,
            dep_skill.id,
            pinned_version=data.pinned_version,
        )
    except SkillDependencyCycle as exc:
        raise HTTPException(
            status_code=409,
            detail=f"技能依赖成环,拒绝声明: {' -> '.join(str(i) for i in exc.cycle)}",
        )
    db.commit()
    view = list_dependencies(db, skill.id)
    created = next(
        (v for v in view if v.depends_on_skill_id == dep_skill.id), None
    )
    if created is None:
        raise HTTPException(status_code=500, detail="依赖边写入失败")
    return SingleResponse(
        data=SkillDependencyResponse(
            skill_id=created.skill_id,
            depends_on_skill_id=created.depends_on_skill_id,
            pinned_version=created.pinned_version,
            current_version=created.current_version,
            stale=created.stale,
        )
    )


@router.delete("/{skill_id}/dependencies/{depends_on_skill_id}")
async def delete_skill_dependency(
    skill_id: int,
    depends_on_skill_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删掉一条依赖边。"""
    skill = _get_visible_skill(db, skill_id, current_user)
    _assert_can_write(skill, current_user)
    removed = remove_dependency(db, skill.id, depends_on_skill_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Dependency not found")
    db.commit()
    return SingleResponse(message="Dependency deleted")


@router.post("/{skill_id}/dependencies/{depends_on_skill_id}/repin")
async def repin_skill_dependency(
    skill_id: int,
    depends_on_skill_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """显式重钉 —— 把钉子移到前置技能的当前版本。

    刻意**没有**自动重钉:课程 lesson 10 强调"父技能钉在 v1 不会神奇地
    升到 v3",升级要显式、要留痕。
    """
    skill = _get_visible_skill(db, skill_id, current_user)
    _assert_can_write(skill, current_user)
    pinned = repin_dependency(db, skill.id, depends_on_skill_id)
    if pinned is None:
        raise HTTPException(status_code=404, detail="Dependency not found")
    db.commit()
    return SingleResponse(message=f"Pinned to {pinned}")

