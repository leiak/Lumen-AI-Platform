from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import Any, Dict, List
from lumen_core.database import get_db
from lumen_api.v1.auth import get_current_user
from lumen_models.user import User
from lumen_models.skill import Skill
from lumen_models.skill_version import SkillVersion
from lumen_schemas.skill import (
    SkillCreate,
    SkillUpdate,
    SkillResponse,
    SkillVersionResponse,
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
    category: str = None,
    page: int = 1,
    page_size: int = 20,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # builtin 技能（tenant_id=NULL）平台可见；自定义技能租户可见
    query = db.query(Skill).filter(
        Skill.is_active == True,
        (Skill.is_builtin == True) | (Skill.tenant_id == current_user.tenant_id)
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
        (Skill.is_builtin == True) | (Skill.tenant_id == current_user.tenant_id)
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
        (Skill.is_builtin == True) | (Skill.tenant_id == current_user.tenant_id)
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
        (Skill.is_builtin == True) | (Skill.tenant_id == current_user.tenant_id)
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
        (Skill.is_builtin == True) | (Skill.tenant_id == current_user.tenant_id)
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
# P2-4: 技能版本化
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
