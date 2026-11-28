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
  RuntimeQuery,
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

/**
 * R6-FE-2 MINOR-2：空白压缩口径逐字对齐 Python str.split()（str.isspace() 集合），
 * 而非 JS \s —— 两者差集：Python 认 U+001C–U+001F/U+0085 为空白（JS \s 不认），
 * Python 不认 U+FEFF/BOM（JS \s 认）。用 JS \s 会造成 2 处判定分歧：
 * BOM 前缀被前端压缩后放行（后端 400）、U+001C 被前端拒绝（后端接受为空格）。
 */
// eslint-disable-next-line no-control-regex -- 逐字镜像 Python str.isspace() 空白集（含 U+001C–U+001F 控制字符）
const PY_WHITESPACE = /[\t\n\v\f\r \u001c-\u001f\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/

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
    const tag = String(item).split(PY_WHITESPACE).filter(Boolean).join(' ')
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

/**
 * SQLite lower() 仅 ASCII A-Z  lowering（后端 ORDER BY / group_by / DELETE 匹配
 * 走 SQL 层 func.lower）；Python str.lower() / JS toLowerCase 是 Unicode。
 * R6-FE-2 MINOR-5d / INFO-4：排序与 SQL 侧比较统一用本函数，避免重音大写标签次序分歧。
 */
export function sqliteLower(s: string): string {
  return s.replace(/[A-Z]/g, (c) => c.toLowerCase())
}

/** 回读排序镜像后端 order_by(func.lower(tag), tag)（ASCII lower 主序 + 原样码位次序） */
export function sortTags(tags: readonly string[]): string[] {
  return [...tags].sort((a, b) => {
    const la = sqliteLower(a)
    const lb = sqliteLower(b)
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
   * P2-1（t_9307e9af）：status/include_revoked 与标签筛选可并存（fleet.py 同一条
   * GET /runtimes 查询路径）；选中「已注销」时以 status=revoked 上送（查看意图）。
   */
  listByTags: (tags: string[], query?: RuntimeQuery): Promise<import('../types').Page<RuntimeInfo>> =>
    apiList<RuntimeInfo>(`/runtimes?${tagFilterQuery(tags)}`, {
      page: query?.page ?? 1,
      page_size: query?.page_size ?? 20,
      ...(query?.status ? { status: query.status } : {}),
      ...(query?.include_revoked !== undefined ? { include_revoked: query.include_revoked } : {}),
    }),
}