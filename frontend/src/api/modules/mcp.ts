/** MCP Server / 工具 API（§7.3）—— 发现路径修正 /mcp-servers/{id}/discover（B-05）；
 * 工具级测试端点未实现（M-05），显式降级。stdio 传输 V1 不交付。 */
import { apiDelete, apiGet, apiList, apiPatch, apiPost, CapabilityUnavailableError } from '../client'
import type { McpServer, McpServerInput, McpServerPatch, McpTool, PageQuery } from '../types'
import type { RequestOptions } from '../client'

export const mcpApi = {
  list: (query: PageQuery = {}) => apiList<McpServer>('/mcp-servers', { ...query }),
  get: (id: string) => apiGet<McpServer>(`/mcp-servers/${id}`),
  create: (body: McpServerInput) => apiPost<McpServer>('/mcp-servers', body),
  update: (id: string, body: McpServerPatch, opts?: RequestOptions) =>
    apiPatch<McpServer>(`/mcp-servers/${id}`, body, opts),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/mcp-servers/${id}`),
  discoverTools: (id: string) => apiPost<{ tools: McpTool[] }>(`/mcp-servers/${id}/discover`),
  /** [NOT_IMPLEMENTED] 后端无工具级 :test —— 显式降级（M-05） */
  testTool: async (_id: string, _toolName: string, _args: Record<string, unknown> = {}): Promise<never> => {
    throw new CapabilityUnavailableError('MCP 工具级测试 tools/{name}:test')
  },
}