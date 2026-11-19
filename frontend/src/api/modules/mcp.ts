/** MCP Server / 工具 API（§7.3） */
import { apiDelete, apiGet, apiPatch, apiPost } from '../client'
import type {
  McpServer,
  McpServerInput,
  McpTool,
  McpToolTestResult,
  Page,
  PageQuery,
} from '../types'
import type { RequestOptions } from '../client'

export const mcpApi = {
  list: (query: PageQuery = {}) => apiGet<Page<McpServer>>('/mcp-servers', { ...query }),
  get: (id: string) => apiGet<McpServer>(`/mcp-servers/${id}`),
  create: (body: McpServerInput) => apiPost<McpServer>('/mcp-servers', body),
  update: (id: string, body: Partial<McpServerInput>, opts?: RequestOptions) =>
    apiPatch<McpServer>(`/mcp-servers/${id}`, body, opts),
  remove: (id: string) => apiDelete<{ ok: boolean }>(`/mcp-servers/${id}`),
  discoverTools: (id: string) => apiPost<{ tools: McpTool[] }>(`/mcp-servers/${id}:discover-tools`),
  testTool: (id: string, toolName: string, args: Record<string, unknown> = {}) =>
    apiPost<McpToolTestResult>(`/mcp-servers/${id}/tools/${encodeURIComponent(toolName)}:test`, {
      arguments: args,
    }),
}