/**
 * v1.3.1 F3 P1（t_25c04358）：企微长连接运行态消费 composable。
 *
 * GET /channels/{id}/status（channels:read）→ data.channel = manager._describe
 * 快照（connected/subscribed/reconnects/heartbeats/card_attention/approval_card…）。
 * attention = cardAttentionInfo 五态消费面：offline/kicked → alert=true
 * （取证约束4：离线期间卡片点击不补投，Console 必须醒目提示）。
 *
 * 状态未知（端点失败/非 wecom 通道）→ state=null、attention=null —— 不臆造告警；
 * 错误经 error/errorCode 明示（503 CHANNEL_RUNTIME_OFFLINE 等）。
 */
import { computed, toValue, type MaybeRefOrGetter } from 'vue'
import { channelsApi } from '@/api/modules/channels'
import type { WecomConnectionState } from '@/api/types'
import { cardAttentionInfo, type CardAttentionInfo } from '@/utils/wecomConnection'
import { useAsyncData } from './useAsyncData'

export function useWecomConnection(channelId: MaybeRefOrGetter<string | null>) {
  const { data, loading, error, errorCode, reload } = useAsyncData<WecomConnectionState | null>(
    async (signal) => {
      const id = toValue(channelId)
      if (!id) return null
      const res = await channelsApi.status(id, {}, { signal })
      return (res.channel ?? null) as WecomConnectionState | null
    },
  )
  const attention = computed<CardAttentionInfo | null>(() => cardAttentionInfo(data.value))
  return { state: data, loading, error, errorCode, attention, refresh: reload }
}