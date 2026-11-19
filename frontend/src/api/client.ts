/**
 * 统一 HTTP 客户端（src/api/ 封装，禁止组件内散落 axios 调用）。
 * - 成功信封 {data, request_id}；分页信封 {items, total, page, page_size, request_id}（平铺，B-01）
 * - 错误信封 {error:{code,message,details}, request_id}
 * - CSRF 双提交：优先读后端下发的 fa_csrf Cookie（刷新后仍在），回退 sessionStorage/内存
 * - 写操作自动附带 Idempotency-Key（后端 ops/tests 强制要求）；支持 If-Match
 * - Mock / 真实后端一键切换：VITE_USE_MOCK 显式优先；否则 VITE_API_BASE_URL 非空走真实后端
 */
import axios, { AxiosError, type AxiosRequestConfig, type InternalAxiosRequestConfig } from 'axios'
import { assertContract, contractGuardEnabled } from './contract'
import type { ApiEnvelope, ApiErrorEnvelope, Page, PageEnvelope } from './types'

export const API_PREFIX = '/api/v1'

/** CSRF Cookie 名（后端 settings.csrf_cookie_name，非 HttpOnly，供双提交读取） */
export const CSRF_COOKIE_NAME = 'fa_csrf'
const CSRF_STORAGE_KEY = 'fa_csrf_token'

/** 是否启用 Mock 层（唯一开关，见 .env.example）。
 * C-01：生产构建硬门控 —— PROD 下无论环境变量如何都禁用 MSW，
 * 配合 main.ts 的动态 import 门控确保 mock 代码不进入生产包。 */
export function useMock(): boolean {
  if (import.meta.env.PROD) return false
  const explicit = import.meta.env.VITE_USE_MOCK
  if (explicit === 'true') return true
  if (explicit === 'false') return false
  return !import.meta.env.VITE_API_BASE_URL
}

/** API 基址（不含 /api/v1 前缀） */
export function apiBaseUrl(): string {
  return import.meta.env.VITE_API_BASE_URL ?? ''
}

export class ApiError extends Error {
  readonly code: string
  readonly status: number
  readonly requestId: string
  readonly details: Record<string, unknown>

  constructor(status: number, body: ApiErrorEnvelope['error'] | null, requestId: string) {
    super(body?.message ?? `请求失败（HTTP ${status}）`)
    this.name = 'ApiError'
    this.code = body?.code ?? 'UNKNOWN'
    this.status = status
    this.requestId = requestId
    this.details = body?.details ?? {}
  }

  /** 用户可读文案（含 request_id 便于报障） */
  get userMessage(): string {
    return `${this.message}（request_id: ${this.requestId || '无'}）`
  }
}

/**
 * 后端能力未就绪（显式降级）。对应需求 §6 保留页面但禁用缺失端点的功能，
 * 禁止用 mock 假装该能力。UI 捕获后展示「后端能力未就绪」。
 */
export class CapabilityUnavailableError extends Error {
  readonly code = 'CAPABILITY_UNAVAILABLE'
  readonly status = 501
  readonly feature: string

  constructor(feature: string) {
    super(`后端能力未就绪：${feature}`)
    this.name = 'CapabilityUnavailableError'
    this.feature = feature
  }
}

/** 生成幂等键（写操作用） */
export function newIdempotencyKey(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `idem-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

// ---------------------------------------------------------------------------
// CSRF token 持久化（B-03）：Cookie 优先 → sessionStorage → 内存
// ---------------------------------------------------------------------------

let csrfTokenMemory: string | null = null

function readCookie(name: string): string | null {
  if (typeof document === 'undefined') return null
  const match = document.cookie.match(new RegExp(`(?:^|;\\s*)${name}=([^;]*)`))
  return match ? decodeURIComponent(match[1]) : null
}

/** 读取当前 CSRF token：后端 Cookie 是权威来源，刷新后依然有效 */
export function getCsrfToken(): string | null {
  return (
    readCookie(CSRF_COOKIE_NAME) ||
    (typeof sessionStorage !== 'undefined' ? sessionStorage.getItem(CSRF_STORAGE_KEY) : null) ||
    csrfTokenMemory
  )
}

/** 登录成功后缓存 token（Cookie 由后端 Set-Cookie 下发；此处做跨刷新回退） */
export function setCsrfToken(token: string | null): void {
  csrfTokenMemory = token
  if (typeof sessionStorage === 'undefined') return
  if (token) sessionStorage.setItem(CSRF_STORAGE_KEY, token)
  else sessionStorage.removeItem(CSRF_STORAGE_KEY)
}

/** 退出登录时清理本地缓存（Cookie 由后端 /auth/logout 清除） */
export function clearCsrfToken(): void {
  setCsrfToken(null)
}

export const http = axios.create({
  baseURL: `${apiBaseUrl()}${API_PREFIX}`,
  timeout: 30000,
  withCredentials: true,
  headers: { 'Content-Type': 'application/json' },
})

const SAFE_METHODS = ['get', 'head', 'options']

http.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  const method = (config.method ?? 'get').toLowerCase()
  // M-03 契约漂移护栏：dev/test 下校验 method+path 必须命中 openapi.json
  if (contractGuardEnabled() && config.url) {
    assertContract(method, config.url)
  }
  if (!SAFE_METHODS.includes(method)) {
    const token = getCsrfToken()
    if (token) config.headers.set('X-CSRF-Token', token)
    // 写操作默认附带幂等键（后端 ops/tests 强制；其余路由忽略该头，无副作用）
    if (!config.headers.has('Idempotency-Key')) {
      config.headers.set('Idempotency-Key', newIdempotencyKey())
    }
  }
  return config
})

http.interceptors.response.use(
  (response) => response,
  (error: AxiosError<ApiErrorEnvelope>) => {
    // 非网络错误（如请求拦截器抛出的契约漂移护栏错误）原样抛出，不包装成 HTTP 0
    if (!error.isAxiosError) return Promise.reject(error)
    const status = error.response?.status ?? 0
    const body = error.response?.data?.error ?? null
    const requestId =
      error.response?.data?.request_id ??
      (error.response?.headers?.['x-request-id'] as string | undefined) ??
      ''
    if (status === 401) {
      // 会话过期：交由 auth store 处理（动态 import 避免循环依赖）
      void import('@/stores/auth').then(({ useAuthStore }) => {
        useAuthStore().handleSessionExpired()
      })
    }
    return Promise.reject(new ApiError(status, body, requestId))
  },
)

/** 解包成功信封 */
function unwrap<T>(envelope: ApiEnvelope<T>): T {
  return envelope.data
}

export interface RequestOptions {
  /** 写操作幂等键；缺省时客户端自动生成 UUID v4（B-10） */
  idempotencyKey?: string
  /** If-Match 乐观锁（配置草稿 PATCH 必填，缺失 428 / 不匹配 409 ETAG_MISMATCH） */
  ifMatch?: string
  signal?: AbortSignal
}

function buildConfig(opts?: RequestOptions): AxiosRequestConfig {
  const headers: Record<string, string> = {}
  if (opts?.idempotencyKey) headers['Idempotency-Key'] = opts.idempotencyKey
  if (opts?.ifMatch) headers['If-Match'] = opts.ifMatch
  return { headers, signal: opts?.signal }
}

// B-10：写操作未显式传幂等键时自动生成 UUID v4（重试/双击安全），在拦截器统一兜底
http.interceptors.request.use((config) => {
  const method = (config.method ?? 'get').toLowerCase()
  if (['post', 'put', 'patch', 'delete'].includes(method) && !config.headers['Idempotency-Key']) {
    config.headers['Idempotency-Key'] = newIdempotencyKey()
  }
  return config
})

export async function apiGet<T>(url: string, params?: Record<string, unknown>, opts?: RequestOptions): Promise<T> {
  const res = await http.get<ApiEnvelope<T>>(url, { ...buildConfig(opts), params })
  return unwrap(res.data)
}

/**
 * 列表查询（B-01）：后端分页信封 total/page/page_size 与 data 平铺，
 * 这里归一化为前端统一的 Page<T>（items/total/page/page_size）。
 */
export async function apiList<T>(url: string, params?: Record<string, unknown>, opts?: RequestOptions): Promise<Page<T>> {
  const res = await http.get<PageEnvelope<T>>(url, { ...buildConfig(opts), params })
  const env = res.data
  // B-01：后端 page() 平铺信封 {items,total,page,page_size,request_id}
  return {
    items: Array.isArray(env.items) ? env.items : [],
    total: env.total ?? 0,
    page: env.page ?? 1,
    page_size: env.page_size ?? (Array.isArray(env.items) ? env.items.length : 0),
  }
}

export async function apiPost<T>(url: string, body?: unknown, opts?: RequestOptions): Promise<T> {
  const res = await http.post<ApiEnvelope<T>>(url, body ?? {}, buildConfig(opts))
  return unwrap(res.data)
}

export async function apiPut<T>(url: string, body?: unknown, opts?: RequestOptions): Promise<T> {
  const res = await http.put<ApiEnvelope<T>>(url, body ?? {}, buildConfig(opts))
  return unwrap(res.data)
}

export async function apiPatch<T>(url: string, body?: unknown, opts?: RequestOptions): Promise<T> {
  const res = await http.patch<ApiEnvelope<T>>(url, body ?? {}, buildConfig(opts))
  return unwrap(res.data)
}

export async function apiDelete<T>(url: string, opts?: RequestOptions, body?: unknown): Promise<T> {
  // 部分 DELETE 端点携带 JSON body（如 /runtime-groups/{id}/members 的 RuntimeGroupMembers）
  const config = buildConfig(opts)
  const res = await http.delete<ApiEnvelope<T>>(url, body === undefined ? config : { ...config, data: body })
  return unwrap(res.data)
}