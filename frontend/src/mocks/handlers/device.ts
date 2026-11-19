/** 设备端 handlers（§7.3：/enroll/runtime、/enroll/node、/devices/rotate；控制台不调用，供联调演示） */
import { http } from 'msw'
import { API, fail, ok } from '../helpers'
import { nodes, nowIso, runtimes, sha256Hex, uuid } from '../db'

/** 已发放的一次性注册 Token（与 resources.ts 的发放逻辑共享语义：仅一次有效） */
export const enrollmentTokens = new Map<string, { kind: 'runtime' | 'node'; target_id: string; expires_at: number }>()

export function registerEnrollmentToken(token: string, kind: 'runtime' | 'node', targetId: string, ttlSeconds: number): void {
  enrollmentTokens.set(token, { kind, target_id: targetId, expires_at: Date.now() + ttlSeconds * 1000 })
}

export const deviceHandlers = [
  http.post(`${API}/enroll/runtime`, async ({ request }) => {
    const body = (await request.json()) as { enrollment_token?: string; runtime_version?: string; protocol_version?: string }
    const entry = body.enrollment_token ? enrollmentTokens.get(body.enrollment_token) : undefined
    if (!entry || entry.kind !== 'runtime' || entry.expires_at < Date.now()) {
      return fail(401, 'INVALID_ENROLLMENT', '注册令牌无效或已过期（一次性令牌仅可使用一次）')
    }
    enrollmentTokens.delete(body.enrollment_token!)
    const rt = runtimes.find((r) => r.id === entry.target_id)
    if (!rt) return fail(404, 'NOT_FOUND', 'Runtime 不存在')
    rt.status = 'online'
    rt.runtime_version = body.runtime_version ?? rt.runtime_version
    rt.protocol_version = body.protocol_version ?? rt.protocol_version
    rt.last_seen_at = nowIso()
    rt.updated_at = nowIso()
    const credential = await sha256Hex(`device:${rt.id}:${Date.now()}`)
    return ok({
      runtime_id: rt.id,
      device_credential_hint: `${credential.slice(0, 8)}…（安全交付，Mock 不回显完整凭证）`,
      control_url: 'wss://console.example.com/api/v1/ws/device',
      desired_version_id: rt.desired_version_id,
    })
  }),
  http.post(`${API}/enroll/node`, async ({ request }) => {
    const body = (await request.json()) as { enrollment_token?: string; supervisor_version?: string; docker_version?: string }
    const entry = body.enrollment_token ? enrollmentTokens.get(body.enrollment_token) : undefined
    if (!entry || entry.kind !== 'node' || entry.expires_at < Date.now()) {
      return fail(401, 'INVALID_ENROLLMENT', '注册令牌无效或已过期')
    }
    enrollmentTokens.delete(body.enrollment_token!)
    const node = nodes.find((n) => n.id === entry.target_id)
    if (!node) return fail(404, 'NOT_FOUND', 'Node 不存在')
    node.status = 'online'
    node.version = body.supervisor_version ?? node.version
    node.docker_version = body.docker_version ?? node.docker_version
    node.last_seen_at = nowIso()
    node.updated_at = nowIso()
    return ok({ node_id: node.id, control_url: 'wss://console.example.com/api/v1/ws/device' })
  }),
  http.post(`${API}/devices/rotate`, async ({ request }) => {
    const body = (await request.json()) as { device_id?: string }
    if (!body.device_id) return fail(422, 'VALIDATION_ERROR', '缺少 device_id')
    const credential = await sha256Hex(`rotate:${body.device_id}:${Date.now()}:${uuid()}`)
    return ok({ device_id: body.device_id, rotated_at: nowIso(), credential_hint: `${credential.slice(0, 8)}…` })
  }),
]