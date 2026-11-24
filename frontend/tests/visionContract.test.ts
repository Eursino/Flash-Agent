/**
 * t_70312917 —— vision 契约同源 parity 测试。
 *
 * golden 由真实后端函数求值生成（分支 t_fd917460 @505f93a）：
 *   console.services.config_service.validate_config_body（partial=true，36 例）
 *   shared.protocols.providers.parse_vision（21 例）
 *   shared.protocols.providers.resolve_vision_route（14 例）
 *   shared.protocols.providers.vision_contract()
 * 探针脚本见工程日志；fixture = tests/fixtures/golden_vision.json（逐字，未手改）。
 *
 * 本测试断言前端镜像（utils/configSchema.ts + utils/visionContract.ts）
 * 对每一例产出与后端逐字一致的结果 —— 校验/错误文案/路由/fail-closed 同源可证。
 */
import { describe, expect, it } from 'vitest'
import { validateConfigBody } from '@/utils/configSchema'
import {
  MAX_PROVIDERS,
  TEXT_ONLY_IMAGE_WARNING,
  VISION_CONTRACT,
  VISION_MAX_BYTES_DEFAULT,
  VISION_MAX_BYTES_RANGE,
  VISION_MAX_IMAGES_DEFAULT,
  VISION_MAX_IMAGES_RANGE,
  VISION_MODES,
  parseVision,
  resolveVisionRoute,
  visionModeLabel,
  visionRouteFromBody,
  visionRouteSummary,
} from '@/utils/visionContract'
import golden from './fixtures/golden_vision.json'

interface ValidateCase { name: string; body: unknown; valid: boolean; errors: string[] }
interface ParseCase { name: string; raw: unknown; ok: boolean; value?: Record<string, unknown>; error?: string }
interface RouteCase { name: string; provider: unknown; providers: unknown; route: Record<string, unknown> }

describe('validateConfigBody —— provider.vision / providers 发布期 schema（golden 36 例，partial=true）', () => {
  for (const c of golden.validate as ValidateCase[]) {
    it(c.name, () => {
      expect(validateConfigBody(c.body, true)).toEqual({ valid: c.valid, errors: c.errors })
    })
  }
})

describe('parseVision —— 运行期能力解析（golden 21 例，错误文案逐字）', () => {
  for (const c of golden.parse_vision as ParseCase[]) {
    it(c.name, () => {
      if (c.ok) {
        expect(parseVision(c.raw)).toEqual(c.value)
      } else {
        expect(() => parseVision(c.raw)).toThrow(c.error)
      }
    })
  }
})

describe('resolveVisionRoute —— 运行期视觉路由（golden 14 例，fail-closed 同源）', () => {
  for (const c of golden.routes as RouteCase[]) {
    it(c.name, () => {
      expect(resolveVisionRoute(c.provider, c.providers)).toEqual(c.route)
    })
  }
})

describe('VISION_CONTRACT —— vision_contract() 逐字镜像', () => {
  it('字段范围/默认值/三模式/双 provider 元数据与后端一致', () => {
    expect(VISION_CONTRACT).toEqual(golden.contract)
  })
  it('常量与契约范围一致', () => {
    expect(VISION_MAX_IMAGES_RANGE).toEqual([1, 10])
    expect(VISION_MAX_BYTES_RANGE).toEqual([1024, 20971520])
    expect(VISION_MAX_IMAGES_DEFAULT).toBe(4)
    expect(VISION_MAX_BYTES_DEFAULT).toBe(10485760)
    expect(MAX_PROVIDERS).toBe(8)
    expect(VISION_MODES).toEqual(['disabled', 'native', 'delegated'])
  })
})

describe('UI 如实表达 —— 纯文本警告 / 双模型绑定摘要', () => {
  it('纯文本警示文案逐字', () => {
    expect(TEXT_ONLY_IMAGE_WARNING).toBe('该模型不支持图片输入')
  })
  it('disabled（无 vision / enabled=false）→ 明示不支持图片输入', () => {
    const noVision = visionRouteFromBody({ provider: { base_url: 'http://llm:8000/v1', model: 'deepseek-chat' } })
    expect(noVision.enabled).toBe(false)
    expect(noVision.mode).toBe('disabled')
    expect(visionRouteSummary(noVision)).toBe('该模型不支持图片输入')
    expect(visionModeLabel('disabled')).toBe('不支持图片输入')
  })
  it('delegated 绑定 → 摘要明示「看图走视觉模型，对话走主模型」', () => {
    const route = visionRouteFromBody({
      provider: { base_url: 'http://llm:8000/v1', model: 'qwen3-8b', vision: { enabled: true, provider: 'vl' } },
      providers: [{ name: 'vl', base_url: 'http://vl:8001/v1', model: 'qwen-vl-max' }],
    })
    expect(route.mode).toBe('delegated')
    expect(route.name).toBe('vl')
    expect(visionRouteSummary(route)).toContain('看图走视觉模型 qwen-vl-max')
    expect(visionRouteSummary(route)).toContain('对话走主模型')
    expect(visionModeLabel('delegated')).toBe('双 provider 委托')
  })
  it('绑定缺失 → fail-closed disabled + 逐字原因（不静默放行）', () => {
    const route = visionRouteFromBody({
      provider: { base_url: 'http://llm:8000/v1', model: 'qwen3-8b', vision: { enabled: true, provider: 'vl' } },
    })
    expect(route.enabled).toBe(false)
    expect(route.error).toBe("vision.provider 'vl' 未在 body.providers 中声明")
    expect(visionRouteSummary(route)).toContain('视觉配置无效')
  })
  it('native → 摘要明示主模型多模态', () => {
    const route = visionRouteFromBody({ provider: { base_url: 'http://llm:8000/v1', model: 'qwen-vl', vision: { enabled: true } } })
    expect(route.mode).toBe('native')
    expect(visionRouteSummary(route)).toContain('原生多模态')
    expect(visionModeLabel('native')).toBe('原生多模态')
  })
})