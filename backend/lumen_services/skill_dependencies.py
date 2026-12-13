"""P2-4: 技能依赖边 + 依赖拓扑序(依赖先行)+ 版本钉住。

课程依据(phase 14 **lesson 10 —— Voyager**):

- Voyager 的 ``Skill.topo_order()`` 用 DFS 后序把技能排成"依赖先行"的
  执行顺序;
- 课程 exercise 1 要求做**依赖环检测**(cycle detector)—— 有环就得
  拒绝,不能排出一个"看着像对"的顺序;
- 课程 exercise 2 是**按技能钉版本**(per-skill version pinning),
  并点名了 composed-skill drift:*"a parent pinned to v1 doesn't
  magically pick up v3."*

本模块提供:

1. **纯函数拓扑排序** —— ``topo_sort(nodes, edges)``,DFS 后序,依赖在前;
   有环抛 ``SkillDependencyCycle``(带环路径)。
2. **依赖边的增删查** —— ``declare_dependency`` / ``remove_dependency`` /
   ``list_dependencies``。声明依赖时**钉住被依赖技能当时的版本**,子技能
   后续升级不会**静默**改变父技能。
3. **陈旧钉子查询** —— ``stale_pins()``:子技能升过版、但父技能还钉在
   旧版本上的那些边。课程精神是"不自动重钉",所以这里只**报**不**改**。
4. **解析顺序** —— ``resolve_order()``:优先按拓扑序;遇到历史遗留的环
   时按调用方给的策略走(strict 抛错 / 非 strict 退回原序并告警)。

术语对照:``skill_id`` 是**依赖方(父)**,"我先要它才能干活";
``depends_on_skill_id`` 是**前置(子)**。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set

from sqlalchemy.orm import Session

from lumen_models.skill import Skill
from lumen_models.skill_dependency import SkillDependency
from lumen_services.skill_versions import (
    compare_versions,
    is_version_compatible,
)

logger = logging.getLogger(__name__)


class SkillDependencyError(Exception):
    """技能依赖相关的基础异常。"""


class SkillDependencyCycle(SkillDependencyError):
    """依赖成环 —— 排不出"依赖先行"的顺序。

    Attributes:
        cycle: 环上的技能 id 路径(首尾是同一个 id,如 ``[3, 5, 3]``)。
    """

    def __init__(self, cycle: Sequence[int]):
        self.cycle = list(cycle)
        super().__init__(
            "技能依赖成环,无法排出依赖先行的顺序: "
            + " -> ".join(str(i) for i in self.cycle)
        )


class SkillDependencyNotFound(SkillDependencyError):
    """要操作的依赖边不存在。"""


@dataclass(frozen=True)
class DependencyView:
    """一条依赖边的只读视图(给 API / 排序用)。

    Attributes:
        skill_id: 依赖方(父技能)。
        depends_on_skill_id: 前置技能(子技能)。
        pinned_version: 父技能钉住的子技能版本(可空 = 没钉)。
        current_version: 子技能**当前**版本号。
        stale: 钉子是否**陈旧**(钉的版本 ≠ 子技能当前版本)。
    """

    skill_id: int
    depends_on_skill_id: int
    pinned_version: Optional[str]
    current_version: Optional[str]
    stale: bool


# ---------------------------------------------------------------------------
# 纯函数:拓扑排序
# ---------------------------------------------------------------------------


def topo_sort(
    nodes: Sequence[int], edges: Mapping[int, Iterable[int]]
) -> List[int]:
    """DFS 后序拓扑排序 —— **依赖先行**。

    Args:
        nodes: 要排序的节点(技能 id)。不在 ``edges`` 里的节点也在结果里。
        edges: ``a -> b`` 表示 **a 依赖 b**(b 是 a 的前置)。

    Returns:
        排好的 id 列表;每个节点的依赖都排在它**前面**。

    Raises:
        SkillDependencyCycle: 图里有环,附环路径。
    """
    node_set: Set[int] = set(nodes)
    # 三态:0 未访问 / 1 在当前 DFS 栈上 / 2 已排完
    state: Dict[int, int] = {}
    stack: List[int] = []
    order: List[int] = []

    def visit(node: int) -> None:
        current = state.get(node, 0)
        if current == 2:
            return
        if current == 1:
            # 又回到栈上的节点 —— 环
            start = stack.index(node)
            raise SkillDependencyCycle(stack[start:] + [node])
        state[node] = 1
        stack.append(node)
        for dep in sorted(edges.get(node, ())):
            if dep in node_set:
                visit(dep)
        stack.pop()
        state[node] = 2
        order.append(node)

    for node in nodes:
        visit(node)
    return order


def build_edge_map(db: Session, skill_ids: Sequence[int]) -> Dict[int, List[int]]:
    """从库里取出这些技能之间的依赖边,组装成 ``topo_sort`` 需要的形状。

    Args:
        db: 数据库会话。
        skill_ids: 参与的技能 id 列表。

    Returns:
        ``{依赖方 id: [前置 id, ...]}``。
    """
    if not skill_ids:
        return {}
    rows = (
        db.query(SkillDependency)
        .filter(
            SkillDependency.skill_id.in_(list(skill_ids)),
            SkillDependency.depends_on_skill_id.in_(list(skill_ids)),
        )
        .all()
    )
    edge_map: Dict[int, List[int]] = {}
    for row in rows:
        edge_map.setdefault(row.skill_id, []).append(row.depends_on_skill_id)
    return edge_map


# ---------------------------------------------------------------------------
# 依赖边
# ---------------------------------------------------------------------------


def would_create_cycle(
    db: Session, skill_id: int, depends_on_skill_id: int
) -> Optional[List[int]]:
    """判断加这条边会不会成环。

    加边 ``skill_id → depends_on_skill_id``(前者依赖后者)成环的条件是:
    被依赖方**已经**(直接或间接)依赖 skill_id。

    Args:
        db: 数据库会话。
        skill_id: 依赖方。
        depends_on_skill_id: 前置。

    Returns:
        成环时返回环路径,不成环返回 None。
    """
    if skill_id == depends_on_skill_id:
        return [skill_id, depends_on_skill_id]

    # 从 depends_on_skill_id 出发,找它(传递)依赖的所有技能。
    seen: Set[int] = set()
    path: List[int] = []
    stack = [depends_on_skill_id]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        path.append(current)
        rows = (
            db.query(SkillDependency.depends_on_skill_id)
            .filter(SkillDependency.skill_id == current)
            .all()
        )
        for (dep_id,) in rows:
            if dep_id == skill_id:
                return path + [skill_id]
            if dep_id not in seen:
                stack.append(dep_id)
    return None


def declare_dependency(
    db: Session,
    skill_id: int,
    depends_on_skill_id: int,
    *,
    pinned_version: Optional[str] = None,
    pin_current: bool = True,
) -> SkillDependency:
    """声明一条依赖边(父技能 → 前置技能),并钉住版本。

    重复声明同一对 (父, 子) 是**改钉子**,不是加第二条边。

    Args:
        db: 数据库会话。
        skill_id: 依赖方(父技能)。
        depends_on_skill_id: 前置技能(子技能)。
        pinned_version: 显式钉住的前置版本;不传时按 ``pin_current``
            钉住前置**当前**版本。
        pin_current: 是否钉住前置当前版本(默认 True)。

    Returns:
        依赖边 ORM 对象(新建或更新)。

    Raises:
        SkillDependencyCycle: 加这条边会成环。
    """
    if skill_id == depends_on_skill_id:
        raise SkillDependencyCycle([skill_id, depends_on_skill_id])

    cycle = would_create_cycle(db, skill_id, depends_on_skill_id)
    if cycle is not None:
        raise SkillDependencyCycle(cycle)

    if pinned_version is None and pin_current:
        dep_skill = (
            db.query(Skill).filter(Skill.id == depends_on_skill_id).first()
        )
        pinned_version = dep_skill.version if dep_skill else None

    edge = (
        db.query(SkillDependency)
        .filter(
            SkillDependency.skill_id == skill_id,
            SkillDependency.depends_on_skill_id == depends_on_skill_id,
        )
        .first()
    )
    if edge is None:
        edge = SkillDependency(
            skill_id=skill_id,
            depends_on_skill_id=depends_on_skill_id,
            pinned_version=pinned_version,
        )
        db.add(edge)
    else:
        if pinned_version is not None:
            edge.pinned_version = pinned_version
    db.flush()
    return edge


def remove_dependency(
    db: Session, skill_id: int, depends_on_skill_id: int
) -> bool:
    """删掉一条依赖边。

    Returns:
        删掉了返回 True;本来就没有返回 False。
    """
    edge = (
        db.query(SkillDependency)
        .filter(
            SkillDependency.skill_id == skill_id,
            SkillDependency.depends_on_skill_id == depends_on_skill_id,
        )
        .first()
    )
    if edge is None:
        return False
    db.delete(edge)
    db.flush()
    return True


def list_dependencies(db: Session, skill_id: int) -> List[DependencyView]:
    """列出一个技能**依赖的**前置技能(带钉子陈旧标记)。

    Args:
        db: 数据库会话。
        skill_id: 依赖方(父技能)。

    Returns:
        依赖视图列表。
    """
    rows = (
        db.query(SkillDependency)
        .filter(SkillDependency.skill_id == skill_id)
        .order_by(SkillDependency.id.asc())
        .all()
    )
    return [_view_for(db, row) for row in rows]


def list_dependents(db: Session, skill_id: int) -> List[DependencyView]:
    """列出**依赖这个技能**的父技能(反向边)。

    场景:子技能升版了,想知道哪些父技能钉在旧版本上。

    Args:
        db: 数据库会话。
        skill_id: 被依赖方(子技能)。

    Returns:
        依赖视图列表(``skill_id`` 字段是父技能 id)。
    """
    rows = (
        db.query(SkillDependency)
        .filter(SkillDependency.depends_on_skill_id == skill_id)
        .order_by(SkillDependency.id.asc())
        .all()
    )
    return [_view_for(db, row) for row in rows]


def _view_for(db: Session, row: SkillDependency) -> DependencyView:
    """把一条边组装成视图(含当前版本 + 陈旧标记)。"""
    dep_skill = (
        db.query(Skill).filter(Skill.id == row.depends_on_skill_id).first()
    )
    current_version = dep_skill.version if dep_skill else None
    stale = False
    if row.pinned_version and current_version:
        stale = compare_versions(row.pinned_version, current_version) != 0
    return DependencyView(
        skill_id=row.skill_id,
        depends_on_skill_id=row.depends_on_skill_id,
        pinned_version=row.pinned_version,
        current_version=current_version,
        stale=stale,
    )


def stale_pins(db: Session, skill_id: int) -> List[DependencyView]:
    """列出钉子**陈旧**的依赖边。

    "陈旧" = 钉住的版本 ≠ 被依赖技能的当前版本。课程精神是**不自动重钉**,
    所以这里只报出来,由人决定要不要重钉。

    Args:
        db: 数据库会话。
        skill_id: 依赖方(父技能)。

    Returns:
        陈旧的依赖视图列表。
    """
    return [view for view in list_dependencies(db, skill_id) if view.stale]


def repin_dependency(
    db: Session,
    skill_id: int,
    depends_on_skill_id: int,
    *,
    pinned_version: Optional[str] = None,
) -> Optional[str]:
    """显式重钉 —— 把父技能的钉子移到被依赖技能的当前版本。

    Args:
        db: 数据库会话。
        skill_id: 依赖方。
        depends_on_skill_id: 前置。
        pinned_version: 显式版本;不传用前置的当前版本。

    Returns:
        新的钉住版本;边不存在时返回 None。
    """
    edge = (
        db.query(SkillDependency)
        .filter(
            SkillDependency.skill_id == skill_id,
            SkillDependency.depends_on_skill_id == depends_on_skill_id,
        )
        .first()
    )
    if edge is None:
        return None
    if pinned_version is None:
        dep_skill = (
            db.query(Skill).filter(Skill.id == depends_on_skill_id).first()
        )
        pinned_version = dep_skill.version if dep_skill else None
    edge.pinned_version = pinned_version
    db.flush()
    return pinned_version


def is_pin_satisfied(db: Session, skill_id: int) -> bool:
    """检查一个技能的所有钉子是否都还满足(没有被依赖技能升过版)。

    Args:
        db: 数据库会话。
        skill_id: 依赖方。

    Returns:
        全部钉子都没陈旧返回 True。
    """
    for view in list_dependencies(db, skill_id):
        if view.pinned_version and view.current_version:
            if not is_version_compatible(view.pinned_version, view.current_version):
                return False
    return True


# ---------------------------------------------------------------------------
# 顺序解析
# ---------------------------------------------------------------------------


def resolve_order(
    db: Session,
    skill_ids: Sequence[int],
    *,
    strict: bool = False,
) -> List[int]:
    """解析一组技能的注入顺序 —— **依赖先行**。

    Args:
        db: 数据库会话。
        skill_ids: 技能 id 列表(通常是主键)。
        strict: True 时遇到环直接抛错;False 时退回**原始顺序**并告警。

    Returns:
        排好的 id 列表。退回原序时返回的是入参的顺序(内容不变)。
    """
    if not skill_ids:
        return []
    edges = build_edge_map(db, skill_ids)
    try:
        return topo_sort(skill_ids, edges)
    except SkillDependencyCycle as exc:
        if strict:
            raise
        logger.warning(
            "技能依赖成环,退回原始顺序注入 (skills=%s, cycle=%s)",
            list(skill_ids),
            exc.cycle,
        )
        return list(skill_ids)


__all__ = [
    "DependencyView",
    "SkillDependencyCycle",
    "SkillDependencyError",
    "SkillDependencyNotFound",
    "build_edge_map",
    "declare_dependency",
    "is_pin_satisfied",
    "list_dependents",
    "list_dependencies",
    "remove_dependency",
    "repin_dependency",
    "resolve_order",
    "stale_pins",
    "topo_sort",
    "would_create_cycle",
]
