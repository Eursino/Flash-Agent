/** MCP Server / 工具 API（§7.3）—— 发现路径修正 /mcp-servers/{id}/discover（B-05）；
 * 工具级测试端点未实现（M-05），显式降级。stdio 传输 V1 不交付。
 * SEC-007：privileged 有效风险级的 create/patch/delete 需附二次确认凭据（cred）。 */
import { apiDelete, apiGet, apiList, apiPatch, apiPost, CapabilityUnavailableError } from '../client'
import type { ConfirmationCredential, McpServer, McpServerInput, McpServerPatch, PageQuery } from '../types'
import type { RequestOptions } from '../client'

/** SEC-007 凭据 → 写操作 opts（无凭据保持原请求形状，由后端闸门 403 触发确认流程） */
function credOpts(cred?: ConfirmationCredential): RequestOptions | undefined {
  return cred ? { confirmation: cred } : undefined
}

export const mcpApi = {
  list: (query: PageQuery = {}) => apiList<McpServer>('/mcp-servers', { ...query }),
  get: (id: string) => apiGet<McpServer>(`/mcp-servers/${id}`),
  /** SEC-007 闸门（risk_level=privileged 时）：intent=创建请求体，target_id=name */
  create: (body: McpServerInput, cred?: ConfirmationCredential) =>
    apiPost<McpServer>('/mcp-servers', body, credOpts(cred)),
  /** SEC-007 闸门（变更后有效风险级=privileged 时）：intent={server_id, changes} */
  update: (id: string, body: McpServerPatch, opts?: RequestOptions, cred?: ConfirmationCredential) =>
    apiPatch<McpServer>(`/mcp-servers/${id}`, body, cred ? { ...opts, confirmation: cred } : opts),
  /** SEC-007 闸门（当前有效风险级=privileged 时）：intent={} */
  remove: (id: string, cred?: ConfirmationCredential) =>
    apiDelete<{ ok: boolean }>(`/mcp-servers/${id}`, credOpts(cred)),
  /** 工具发现：POST /mcp-servers/{id}/discover 返回更新后的 McpServerOut（含 tools） */
  discoverTools: (id: string) => apiPost<McpServer>(`/mcp-servers/${id}/discover`),
  /** [NOT_IMPLEMENTED] 后端无工具级 :test —— 显式降级（M-05） */
  testTool: async (_id: string, _toolName: string, _args: Record<string, unknown> = {}): Promise<never> => {
    throw new CapabilityUnavailableError('MCP 工具级测试 tools/{name}:test')
  },
}