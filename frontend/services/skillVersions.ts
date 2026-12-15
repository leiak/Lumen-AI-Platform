// frontend/services/skillVersions.ts
// P2-4 — 技能版本化 + 依赖边的前端 API。
//
// 后端这套能力早就 ship 了(GET /skills/{id}/versions、POST /skills/{id}/rollback、
// GET /skills/{id}/dependencies、POST /skills/{id}/dependencies/{dep}/repin),
// 但前端一直没有入口 —— 用户看不到版本历史,也查不到依赖钉子是否陈旧。
// 这里补上服务层,UI 在 components/skills/SkillVersionDrawer.tsx。
import api from "./auth";
import type { ApiResponse } from "@/types/api";

/** 技能的一个版本快照(后端 skill_versions 表的一行)。 */
export interface SkillVersion {
  id: number;
  skill_id: number;
  version: string;
  name: string;
  description?: string | null;
  category?: string | null;
  content?: string | null;
  type: string;
  change_note?: string | null;
  created_by?: number | null;
  created_at: string;
}

/**
 * 一条技能依赖边。
 *
 * ``stale=true`` 表示前置技能升过版,而本技能还钉在旧版本上 ——
 * 课程精神是**不自动重钉**,所以这里只报出来,由人决定要不要重钉。
 */
export interface SkillDependency {
  skill_id: number;
  depends_on_skill_id: number;
  pinned_version?: string | null;
  current_version?: string | null;
  stale: boolean;
}

export const skillVersionApi = {
  /** 列出一个技能的历史版本(新 → 旧)。 */
  listVersions: (skillId: number) =>
    api.get<ApiResponse<SkillVersion[]>>(`/skills/${skillId}/versions`),

  /**
   * 回滚到某个历史版本。
   *
   * 历史不删 —— 正文取自目标版本,但写成**新版本**(当前版本号 +1),
   * 所以"谁在什么时候退回了哪一版"永远查得到。
   */
  rollback: (skillId: number, version: string, note?: string) =>
    api.post<ApiResponse<unknown>>(`/skills/${skillId}/rollback`, {
      version,
      note,
    }),

  /** 列出本技能依赖的前置技能(含钉子陈旧标记)。 */
  listDependencies: (skillId: number) =>
    api.get<ApiResponse<SkillDependency[]>>(`/skills/${skillId}/dependencies`),

  /** 显式重钉 —— 把钉子移到前置技能的当前版本。 */
  repin: (skillId: number, dependsOnSkillId: number) =>
    api.post<ApiResponse<unknown>>(
      `/skills/${skillId}/dependencies/${dependsOnSkillId}/repin`,
    ),

  /** 声明依赖(注入时前置技能排前面)。 */
  declareDependency: (
    skillId: number,
    dependsOnSkillId: number,
    pinnedVersion?: string,
  ) =>
    api.post<ApiResponse<SkillDependency>>(`/skills/${skillId}/dependencies`, {
      depends_on_skill_id: dependsOnSkillId,
      pinned_version: pinnedVersion,
    }),

  /** 删掉一条依赖边。 */
  deleteDependency: (skillId: number, dependsOnSkillId: number) =>
    api.delete<ApiResponse<unknown>>(
      `/skills/${skillId}/dependencies/${dependsOnSkillId}`,
    ),
};
