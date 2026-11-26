/**
 * Runtime 标签 API（CM-006；R6-P3-1 前端入口补齐）。
 *
 * 契约单源：backend console/api/routes/fleet.py 标签路由组 + docs/contracts/openapi.json：
 * - GET    /runtimes/{id}/tags        回读（服务端排序去重）
 * - PUT    /runtimes/{id}/tags        整体覆盖（幂等；空数组 = 清空）
 * - DELETE /runtimes/{id}/tags/{tag}  删除单个标签（大小写重复行整组删除）
 * - GET    /runtime-tags              全量标签表（tag + runtime_count，分页）
 * - GET    /runtimes?tag=a&tag=b      服务端 AND 过滤（重复参数，大小写不敏感）
 *
 * 规范化规则逐字镜像 fleet.py::_normalize_tags（R6 D3/D4/D5 实测口径）：
 * 空白压缩 → 非空 → ≤32 字符 → 字符集 [\w .:+-]（Python \w 含 CJK）→
 * 大小写不敏感去重保留首个写法 → ≤20 个。错误码/文案与后端一致
 * （INVALID_TAG / TOO_MANY_TAGS），供 UI 写前预检与 MSW 演示层共用。
 */
import { apiDelete, apiGet, apiList, apiListAll, apiPut } from '../client'
import type {
  PageQuery,
  RuntimeInfo,
  RuntimeTagSummary,
  RuntimeTags,
  RuntimeTagsUpdate,
} from '../types'

/** 单标签最大长度（fleet.py::_TAG_MAX_LEN） */
export const TAG_MAX_LEN = 32
/** 单台 Runtime 标签上限（fleet.py::_MAX_TAGS_PER_RUNTIME） */
export const MAX_TAGS_PER_RUNTIME = 20

/**
 * 字符集镜像 fleet.py::_TAG_PATTERN = ^[\w .:+\-]+$。
 * Python3 \w = Unicode 字母/数字/下划线（含 CJK）→ JS 用 \p{L}\p{N}_（/u）。
 * 刻意排除 / , " ' < > 反引号与控制字符（路径/多值分隔冲突 + 存储型 XSS）。
 */
const TAG_PATTERN = /^[\p{L}\p{N}_ .:+-]+$/u

export interface TagNormalizeError {
  code: 'INVALID_TAG' | 'TOO_MANY_TAGS'
  message: string
  details?: Record<string, unknown>
}

export type TagNormalizeResult =
  | { ok: true; tags: string[] }
  | { ok: false; error: TagNormalizeError }

/**
 * 规范化标签集合（镜像 _normalize_tags）：
 * 空白压缩（" ".join(str(raw).split())）→ 空 400 → 超长 400 → 非法字符集 400 →
 * 大小写不敏感去重保留首个写法 → 超量 400。首个错误即返回（与后端一致）。
 */
export function normalizeTags(raw: readonly string[]): TagNormalizeResult {
  const seen = new Set<string>()
  const out: string[] = []
  for (const item of raw) {
    const tag = String(item).split(/\s+/).filter(Boolean).join(' ')
    if (!tag) {
      return { ok: false, error: { code: 'INVALID_TAG', message: '标签不能为空' } }
    }
    // Python len() 数码位；JS .length 数 UTF-16 单元 → 展开码位保持同口径
    if ([...tag].length > TAG_MAX_LEN) {
      return {
        ok: false,
        error: {
          code: 'INVALID_TAG',
          message: `标签长度不能超过 ${TAG_MAX_LEN} 个字符`,
          details: { tag: tag.slice(0, 64) },
        },
      }
    }
    if (!TAG_PATTERN.test(tag)) {
      return {
        ok: false,
        error: {
          code: 'INVALID_TAG',
          message: '标签只能包含字母、数字、下划线、空格与 . : + -',
          details: { tag, allowed: '[\\w .:+\\-]' },
        },
      }
    }
    const key = tag.toLowerCase()
    if (!seen.has(key)) {
      seen.add(key)
      out.push(tag)
    }
  }
  if (out.length > MAX_TAGS_PER_RUNTIME) {
    return {
      ok: false,
      error: {
        code: 'TOO_MANY_TAGS',
        message: `单台 Runtime 最多 ${MAX_TAGS_PER_RUNTIME} 个标签`,
        details: { max: MAX_TAGS_PER_RUNTIME },
      },
    }
  }
  return { ok: true, tags: out }
}

/** 单标签写前预检（UI 实时反馈）；合法返回 null */
export function validateTag(raw: string): TagNormalizeError | null {
  const r = normalizeTags([raw])
  return r.ok ? null : r.error
}

/** 回读排序镜像后端 order_by(func.lower(tag), tag)（大小写不敏感主序 + 原样次序） */
export function sortTags(tags: readonly string[]): string[] {
  return [...tags].sort((a, b) => {
    const la = a.toLowerCase()
    const lb = b.toLowerCase()
    if (la < lb) return -1
    if (la > lb) return 1
    return a < b ? -1 : a > b ? 1 : 0
  })
}

/**
 * GET /runtimes 的 tag 重复键查询串。
 * axios 默认数组序列化会带 []（tag[]=a），与后端 Query(list[str]) 的重复键
 * （tag=a&tag=b）不符 → 手工 URLSearchParams.append 逐值追加（含 CJK/空格编码）。
 */
export function tagFilterQuery(tags: readonly string[]): string {
  const qs = new URLSearchParams()
  for (const t of tags) qs.append('tag', t)
  return qs.toString()
}

export const runtimeTagsApi = {
  /** 回读标签（权威来源；服务端排序去重） */
  get: (runtimeId: string): Promise<RuntimeTags> =>
    apiGet<RuntimeTags>(`/runtimes/${runtimeId}/tags`),

  /** 整体覆盖（幂等）：空数组 = 清空。写前建议先 normalizeTags 预检 */
  replace: (runtimeId: string, tags: string[]): Promise<RuntimeTags> =>
    apiPut<RuntimeTags>(`/runtimes/${runtimeId}/tags`, { tags } satisfies RuntimeTagsUpdate),

  /** 删除单个标签（大小写不敏感；未命中 404 TAG_NOT_FOUND） */
  remove: (runtimeId: string, tag: string): Promise<RuntimeTags> =>
    apiDelete<RuntimeTags>(`/runtimes/${runtimeId}/tags/${encodeURIComponent(tag)}`),

  /** 全量标签表（分页；tag + runtime_count） */
  vocabulary: (query?: PageQuery): Promise<import('../types').Page<RuntimeTagSummary>> =>
    apiList<RuntimeTagSummary>('/runtime-tags', {
      page: query?.page ?? 1,
      page_size: query?.page_size ?? 20,
    }),

  /** 全量标签表（下拉候选用，逐页拉全） */
  vocabularyAll: (): Promise<RuntimeTagSummary[]> => apiListAll<RuntimeTagSummary>('/runtime-tags'),

  /**
   * 服务端标签 AND 过滤：多标签 = 交集（大小写不敏感）；
   * 非法字符集由后端 400 INVALID_TAG 拒绝（R6 D5）。
   */
  listByTags: (tags: string[], query?: PageQuery): Promise<import('../types').Page<RuntimeInfo>> =>
    apiList<RuntimeInfo>(`/runtimes?${tagFilterQuery(tags)}`, {
      page: query?.page ?? 1,
      page_size: query?.page_size ?? 20,
    }),
}