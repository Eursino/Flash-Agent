/**
 * MSW Mock 入口：仅 VITE_USE_MOCK 时由 main.ts 动态导入（真实后端模式不会打包执行）。
 * 一键切换见 .env.example；Mock 覆盖 §7.3 全部端点 + [EXT] 扩展端点。
 */
import { setupWorker } from 'msw/browser'
import { initDb } from './db'
import { authHandlers } from './handlers/auth'
import { resourceHandlers } from './handlers/resources'
import { configHandlers } from './handlers/config'
import { runnerPolicyHandlers } from './handlers/runnerPolicy'
import { opsHandlers } from './handlers/ops'
import { provisioningHandlers } from './handlers/provisioning'
import { confirmationHandlers } from './handlers/confirmations'
import { adminHandlers } from './handlers/admin'
import { deviceHandlers } from './handlers/device'
import { skillHandlers } from './handlers/skills'
import { initSkillDb } from './skillDb'

export const worker = setupWorker(
  ...authHandlers,
  ...resourceHandlers,
  ...configHandlers,
  ...runnerPolicyHandlers,
  ...opsHandlers,
  ...provisioningHandlers,
  ...confirmationHandlers,
  ...adminHandlers,
  ...deviceHandlers,
  ...skillHandlers,
)

/** 初始化内存数据库（口令哈希等异步种子）后启动 Service Worker */
export async function startMock(): Promise<void> {
  await initDb()
  await initSkillDb()
  await worker.start({ onUnhandledRequest: 'bypass', quiet: true })
}