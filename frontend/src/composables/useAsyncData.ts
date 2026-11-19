/** 三层状态（加载中/空/错误）通用数据加载 composable（§6.3） */
import { computed, ref, type Ref } from 'vue'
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
  fetcher: () => Promise<T>,
  emptyCheck: (data: T) => boolean = () => false,
): AsyncData<T> {
  const data = ref<T | null>(null) as Ref<T | null>
  const loading = ref(false)
  const error = ref<string | null>(null)
  const errorCode = ref<string | null>(null)
  const isEmpty = computed(() => data.value !== null && emptyCheck(data.value))

  async function reload(): Promise<void> {
    loading.value = true
    error.value = null
    errorCode.value = null
    try {
      data.value = await fetcher()
    } catch (e) {
      if (e instanceof ApiError) {
        error.value = e.userMessage
        errorCode.value = e.code
      } else {
        error.value = e instanceof Error ? e.message : '未知错误'
        errorCode.value = 'UNKNOWN'
      }
    } finally {
      loading.value = false
    }
  }

  return { data, loading, error, errorCode, isEmpty, reload }
}

/** 从错误对象提取用户可读文案 */
export function errorMessage(e: unknown): string {
  if (e instanceof ApiError) return e.userMessage
  return e instanceof Error ? e.message : '未知错误'
}