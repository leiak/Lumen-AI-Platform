"""P2-4: 技能版本化服务 —— 版本号语义 + 历史快照 + 回滚。

课程依据(phase 14 **lesson 10 —— Voyager**):

- ``SkillLibrary.register()`` 遇到同名技能不是覆盖,而是 ``version += 1``
  并把旧正文推进 ``history``;
- 课程点名 **composed-skill drift**:*"Version skills; a parent pinned to
  v1 doesn't magically pick up v3."*

本模块提供三块能力:

1. **版本号语义**(纯函数,确定性)—— 解析 / 比较 / 推进 / 范围匹配;
2. **历史快照** —— 每次内容变更往 ``skill_versions`` 写一行;
3. **回滚** —— 从历史版本取正文,但写成**新版本**(历史不删,行留着可审计)。

**版本推进由调用方显式触发**,不做隐式自动 bump:内容变了但没人说要改
版本的时候,自动 bump 会让"这个版本到底是什么"变得不可知。

调用顺序约定(重要):

    snapshot_skill_version(db, skill, ...)   # ← 先拍旧内容的快照
    skill.content = new_content             # ← 再改
    advance_skill_version(db, skill, ...)    # ← 最后推进版本并记新内容

先拍后改 —— 反过来会把新内容记成旧版本。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from lumen_models.skill import Skill
from lumen_models.skill_version import SkillVersion

logger = logging.getLogger(__name__)


#: 默认版本号 —— 新建技能的初始版本。
DEFAULT_VERSION = "1.0.0"

#: 版本号格式:数字.数字.数字(允许两段 "1.2" / 一段 "1")。
_VERSION_RE = re.compile(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?\s*$")


class SkillVersionError(Exception):
    """技能版本相关的基础异常。"""


class SkillVersionNotFound(SkillVersionError):
    """要操作的版本在历史表里不存在。"""


# ---------------------------------------------------------------------------
# 版本号(纯函数)
# ---------------------------------------------------------------------------


def parse_version(version: Optional[str]) -> Tuple[int, int, int]:
    """解析版本号成 ``(major, minor, patch)``。

    容错:``None`` / 空串 / 非法格式都当 ``0.0.0``(而不是抛异常)——
    历史数据里可能躺着各种奇形怪状的版本号,读路径不该被它炸掉。

    Args:
        version: 版本号字符串(如 ``"1.2.3"``)。

    Returns:
        三元组;解析不出来时是 ``(0, 0, 0)``。
    """
    if not version:
        return (0, 0, 0)
    m = _VERSION_RE.match(str(version))
    if not m:
        return (0, 0, 0)
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    return (major, minor, patch)


def format_version(parts: Tuple[int, int, int]) -> str:
    """把 ``(major, minor, patch)`` 格式化回字符串。"""
    return "{}.{}.{}".format(*parts)


def normalize_version(version: Optional[str]) -> str:
    """把任意写法的版本号规整成 ``"major.minor.patch"``。"""
    return format_version(parse_version(version))


def compare_versions(left: Optional[str], right: Optional[str]) -> int:
    """比较两个版本号。

    Returns:
        ``-1`` = left < right,``0`` = 相等,``1`` = left > right。
    """
    a = parse_version(left)
    b = parse_version(right)
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


def bump_version(
    version: Optional[str], kind: str = "patch"
) -> str:
    """推进版本号。

    Args:
        version: 当前版本号。
        kind: ``"patch"``(1.2.3 → 1.2.4)/ ``"minor"``(→ 1.3.0)/
            ``"major"``(→ 2.0.0)。

    Returns:
        新版本号。
    """
    major, minor, patch = parse_version(version)
    if kind == "major":
        return format_version((major + 1, 0, 0))
    if kind == "minor":
        return format_version((major, minor + 1, 0))
    return format_version((major, minor, patch + 1))


def is_version_compatible(spec: Optional[str], version: Optional[str]) -> bool:
    """版本范围匹配(给"依赖声明"用)。

    支持的写法:

    - ``None`` / ``""`` / ``"*"`` —— 任意版本都兼容;
    - ``"1.2.3"`` —— 精确匹配;
    - ``"^1.2.0"`` —— 同 major 且 ≥ 该版本(1.2.0 ≤ v < 2.0.0);
    - ``"~1.2.0"`` —— 同 major.minor 且 ≥ 该版本(1.2.0 ≤ v < 1.3.0);
    - ``">=1.0.0"`` —— 大于等于;
    - ``"1.x"`` —— 同 major 的任意版本。

    Args:
        spec: 版本范围表达式。
        version: 待检查的版本号。

    Returns:
        兼容返回 True。
    """
    if not spec or str(spec).strip() in ("*", "any", "latest"):
        return True
    spec = str(spec).strip()
    target = parse_version(version)

    if spec.startswith(">="):
        return target >= parse_version(spec[2:])
    if spec.startswith(">"):
        return target > parse_version(spec[1:])
    if spec.startswith("<="):
        return target <= parse_version(spec[2:])
    if spec.startswith("<"):
        return target < parse_version(spec[1:])
    if spec.startswith("=="):
        spec = spec[2:].strip()
    if spec.startswith("^"):
        base = parse_version(spec[1:])
        return target >= base and target[0] == base[0]
    if spec.startswith("~"):
        base = parse_version(spec[1:])
        return target >= base and target[:2] == base[:2]

    # "1.x" / "1.*" —— 同 major 任意版本
    if spec.endswith(".x") or spec.endswith(".*"):
        base_major = parse_version(spec[:-2])[0]
        return target[0] == base_major

    return target == parse_version(spec)


# ---------------------------------------------------------------------------
# 历史快照
# ---------------------------------------------------------------------------


def _state_of(skill: Skill) -> Dict[str, Any]:
    """取一个技能当前的状态字段(写快照用)。"""
    return {
        "name": skill.name,
        "description": skill.description,
        "category": skill.category,
        "content": skill.content,
        "type": skill.type,
    }


def get_version_row(
    db: Session, skill_id: int, version: str
) -> Optional[SkillVersion]:
    """按 (skill_id, version) 取一条历史快照。"""
    return (
        db.query(SkillVersion)
        .filter(
            SkillVersion.skill_id == skill_id,
            SkillVersion.version == version,
        )
        .first()
    )


def snapshot_skill_version(
    db: Session,
    skill: Skill,
    *,
    change_note: Optional[str] = None,
    created_by: Optional[int] = None,
) -> Optional[str]:
    """把技能**当前**状态写进历史表(版本号 = ``skill.version``)。

    幂等:同一个 (skill_id, version) 已有快照就跳过 —— 老技能在被改动
    之前没有基线快照,补一张时不能跟已有的重复。

    Args:
        db: 数据库会话。
        skill: 目标技能(需已 flush,拿得到 id)。
        change_note: 这次变更的说明。
        created_by: 操作人 id。

    Returns:
        快照的版本号;已存在同版本快照时返回 None(没写新的)。
    """
    version = skill.version or DEFAULT_VERSION
    if get_version_row(db, skill.id, version) is not None:
        return None
    state = _state_of(skill)
    db.add(
        SkillVersion(
            skill_id=skill.id,
            tenant_id=skill.tenant_id,
            version=version,
            name=state["name"] or "",
            description=state["description"],
            category=state["category"],
            content=state["content"],
            type=state["type"] or "prompt",
            change_note=change_note,
            created_by=created_by,
        )
    )
    db.flush()
    return version


def advance_skill_version(
    db: Session,
    skill: Skill,
    *,
    change_note: Optional[str] = None,
    created_by: Optional[int] = None,
    bump: str = "patch",
) -> str:
    """推进版本号,并把技能**当前**状态记成新版本的快照。

    调用前应该已经改完内容(``skill.content`` 等)。

    Args:
        db: 数据库会话。
        skill: 目标技能。
        change_note: 这次变更的说明。
        created_by: 操作人 id。
        bump: 推进方式(``patch`` / ``minor`` / ``major``)。

    Returns:
        新版本号。
    """
    new_version = bump_version(skill.version or DEFAULT_VERSION, bump)
    skill.version = new_version
    state = _state_of(skill)
    db.add(
        SkillVersion(
            skill_id=skill.id,
            tenant_id=skill.tenant_id,
            version=new_version,
            name=state["name"] or "",
            description=state["description"],
            category=state["category"],
            content=state["content"],
            type=state["type"] or "prompt",
            change_note=change_note,
            created_by=created_by,
        )
    )
    db.flush()
    return new_version


def list_versions(
    db: Session, skill_id: int, *, limit: int = 100
) -> List[SkillVersion]:
    """列出一个技能的历史版本(新 → 旧)。"""
    return (
        db.query(SkillVersion)
        .filter(SkillVersion.skill_id == skill_id)
        .order_by(SkillVersion.created_at.desc(), SkillVersion.id.desc())
        .limit(limit)
        .all()
    )


def rollback_skill(
    db: Session,
    skill: Skill,
    version: str,
    *,
    created_by: Optional[int] = None,
    note: Optional[str] = None,
) -> str:
    """回滚到某个历史版本。

    **不删历史** —— 正文取自目标版本,但写成**新版本**(当前版本号 +1),
    所以"谁在什么时候退回了哪一版"永远查得到。

    Args:
        db: 数据库会话。
        skill: 目标技能。
        version: 要回滚到的版本号。
        created_by: 操作人 id。
        note: 变更说明(默认 "回滚到 vX")。

    Returns:
        回滚后的新版本号。
    """
    target = get_version_row(db, skill.id, version)
    if target is None:
        raise SkillVersionNotFound(
            f"技能 {skill.id} 没有版本 {version} 的历史快照"
        )
    # 先把当前状态存成快照(它也是历史的一部分)
    snapshot_skill_version(
        db, skill, change_note=f"回滚到 v{version} 之前的快照", created_by=created_by,
    )
    skill.name = target.name
    skill.description = target.description
    skill.category = target.category
    skill.content = target.content
    skill.type = target.type
    return advance_skill_version(
        db,
        skill,
        change_note=note or f"回滚到 v{version}",
        created_by=created_by,
    )


__all__ = [
    "DEFAULT_VERSION",
    "SkillVersionError",
    "SkillVersionNotFound",
    "advance_skill_version",
    "bump_version",
    "compare_versions",
    "format_version",
    "get_version_row",
    "is_version_compatible",
    "list_versions",
    "normalize_version",
    "parse_version",
    "rollback_skill",
    "snapshot_skill_version",
]
