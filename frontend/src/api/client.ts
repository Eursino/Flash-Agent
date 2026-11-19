/**
 * 统一 HTTP 客户端（src/api/ 封装，禁止组件内散落 axios 调用）。
 * - 成功信封 {data, request_id}；错误信封 {error:{code,message,details}, request_id}
 * - CSRF token 自动附带（auth/me 下发）；写操作支持 Idempotency-Key / If-Match
 * - Mock / 真实后端一键切换：VITE_USE_MOCK 显式优先；否则 VITE_API_BASE_URL 非空走真实后端
 */
import axios, { AxiosError, type AxiosRequestConfig, type InternalAxiosRequestConfig } from 'axios'
import type { ApiEnvelope, ApiErrorEnvelope } from './types'

export const API_PREFIX = '/api/v1'

/** 是否启用 Mock 层（唯一开关，见 .env.example） */
export function useMock(): boolean {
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

let csrfToken: string | null = null

export function setCsrfToken(token: string | null): void {
  csrfToken = token
}

export const http = axios.create({
  baseURL: `${apiBaseUrl()}${API_PREFIX}`,
  timeout: 30000,
  withCredentials: true,
  headers: { 'Content-Type': 'application/json' },
})

http.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  const method = (config.method ?? 'get').toLowerCase()
  if (csrfToken && !['get', 'head', 'options'].includes(method)) {
    config.headers.set('X-CSRF-Token', csrfToken)
  }
  return config
})

http.interceptors.response.use(
  (response) => response,
  (error: AxiosError<ApiErrorEnvelope>) => {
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
  idempotencyKey?: string
  ifMatch?: string
  signal?: AbortSignal
}

function buildConfig(opts?: RequestOptions): AxiosRequestConfig {
  const headers: Record<string, string> = {}
  if (opts?.idempotencyKey) headers['Idempotency-Key'] = opts.idempotencyKey
  if (opts?.ifMatch) headers['If-Match'] = opts.ifMatch
  return { headers, signal: opts?.signal }
}

export async function apiGet<T>(url: string, params?: Record<string, unknown>, opts?: RequestOptions): Promise<T> {
  const res = await http.get<ApiEnvelope<T>>(url, { ...buildConfig(opts), params })
  return unwrap(res.data)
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

export async function apiDelete<T>(url: string, opts?: RequestOptions): Promise<T> {
  const res = await http.delete<ApiEnvelope<T>>(url, buildConfig(opts))
  return unwrap(res.data)
}