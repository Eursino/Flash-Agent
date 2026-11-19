/** 三层状态（加载中/空/错误）通用数据加载 composable（§6.3）。
 * MINOR-3：请求序号 + AbortController 防「旧响应覆盖新响应」——
 * 快速切换筛选/分页时，过期请求的结果与错误一律丢弃；
 * fetcher 可接收 signal 透传给 api 层（RequestOptions.signal 已支持）。 */
import { computed, getCurrentScope, onScopeDispose, ref, type Ref } from 'vue'
import { ApiError } from '@/api/client'

export interface AsyncData<T> {
  data: Ref<T | null>
  loading: Ref<boolean>
  error: Ref<string | null>
  errorCode: Ref<string | null>
  isEmpty: Ref<boolean>
  reload: () => Promise<void>
}

export function useAsyncData<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  emptyCheck: (data: T) => boolean = () => false,
): AsyncData<T> {
  const data = ref<T | null>(null) as Ref<T | null>
  const loading = ref(false)
  const error = ref<string | null>(null)
  const errorCode = ref<string | null>(null)
  const isEmpty = computed(() => data.value !== null && emptyCheck(data.value))

  let seq = 0
  let controller: AbortController | null = null

  async function reload(): Promise<void> {
    const mySeq = ++seq
    controller?.abort()
    const ctrl = new AbortController()
    controller = ctrl
    loading.value = true
    error.value = null
    errorCode.value = null
    try {
      const result = await fetcher(ctrl.signal)
      if (mySeq !== seq) return // 已有更新的请求：丢弃过期响应
      data.value = result
    } catch (e) {
      if (mySeq !== seq || ctrl.signal.aborted) return // 过期/主动取消不视为错误
      if (e instanceof ApiError) {
        error.value = e.userMessage
        errorCode.value = e.code
      } else {
        error.value = e instanceof Error ? e.message : '未知错误'
        errorCode.value = 'UNKNOWN'
      }
    } finally {
      if (mySeq === seq) loading.value = false
    }
  }

  // 组件卸载时取消在途请求（仅在有效 effect scope 内注册，测试直调不告警）
  if (getCurrentScope()) {
    onScopeDispose(() => {
      seq += 1
      controller?.abort()
    })
  }

  return { data, loading, error, errorCode, isEmpty, reload }
}

/** 从错误对象提取用户可读文案 */
export function errorMessage(e: unknown): string {
  if (e instanceof ApiError) return e.userMessage
  return e instanceof Error ? e.message : '未知错误'
}