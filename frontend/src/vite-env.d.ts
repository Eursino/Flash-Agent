/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** API 基础地址（不含 /api/v1），留空为同源 */
  readonly VITE_API_BASE_URL?: string
  /** 是否启用 MSW Mock */
  readonly VITE_USE_MOCK?: string
  /** WebSocket 事件地址覆盖 */
  readonly VITE_WS_URL?: string
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}

declare module '*.vue' {
  import type { DefineComponent } from 'vue'
  const component: DefineComponent<Record<string, unknown>, Record<string, unknown>, unknown>
  export default component
}