<script setup lang="ts">
/** t_70312917：vision 能力声明 + 双 provider 组合的结构化编辑器。
 *
 * 契约源 = 后端分支 t_fd917460（shared/protocols/providers.py::parse_vision /
 * resolve_vision_route / vision_contract + config_schema.py::provider.vision / providers）。
 * - 表单写入 body.provider.vision 与 body.providers（props 入 / emit 出，不直接改 props）；
 * - 实时路由预览与运行期 resolve_vision_route 同源：disabled 明示「该模型不支持图片输入」，
 *   delegated 明示「看图走视觉模型，对话走主模型」，非法配置/绑定缺失 fail-closed 逐字提示；
 * - 发布期 schema 校验由 ConfigBodyEditor 的 validateConfigBody 同源兜底（本组件不重复造校验）。
 */
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { canonicalJsonString } from '@/utils/configSchema'
import {
  MAX_PROVIDERS,
  TEXT_ONLY_IMAGE_NOTE,
  TEXT_ONLY_IMAGE_WARNING,
  VISION_MAX_BYTES_DEFAULT,
  VISION_MAX_BYTES_RANGE,
  VISION_MAX_IMAGES_DEFAULT,
  VISION_MAX_IMAGES_RANGE,
  formatBytesMiB,
  resolveVisionRoute,
  visionModeLabel,
  visionRouteSummary,
} from '@/utils/visionContract'
import type { VisionRoute } from '@/utils/visionContract'

const props = defineProps<{ body: Record<string, unknown> | null }>()
const emit = defineEmits<{ (e: 'patch', section: Record<string, unknown>): void }>()

type RouteKind = 'native' | 'bind' | 'inline'
interface ProviderRow {
  name: string
  label: string
  base_url: string
  model: string
  vendor: string
  api_key_ref: string
}

const VENDOR_ENUM = ['llama_cpp', 'vllm', 'strata', 'deepseek', 'openai_compatible', 'generic']

const enabled = ref(false)
const kind = ref<RouteKind>('native')
const bindName = ref('')
const inlineBaseUrl = ref('')
const inlineModel = ref('')
const inlineKeyRef = ref('')
const maxImages = ref(VISION_MAX_IMAGES_DEFAULT)
const maxBytes = ref(VISION_MAX_BYTES_DEFAULT)
const rows = ref<ProviderRow[]>([])

function emptyRow(): ProviderRow {
  return { name: '', label: '', base_url: '', model: '', vendor: '', api_key_ref: '' }
}

/** 从 body 初始化表单（外部 JSON 变化时重载；见 watch） */
function initFromBody(body: Record<string, unknown> | null): void {
  const provider = (body?.provider ?? {}) as Record<string, unknown>
  const vision = (provider.vision ?? {}) as Record<string, unknown>
  enabled.value = vision.enabled === true
  maxImages.value = typeof vision.max_images === 'number' ? vision.max_images : VISION_MAX_IMAGES_DEFAULT
  maxBytes.value = typeof vision.max_bytes === 'number' ? vision.max_bytes : VISION_MAX_BYTES_DEFAULT
  const bound = typeof vision.provider === 'string' ? vision.provider : ''
  const inline = typeof vision.base_url === 'string' ? vision.base_url : ''
  bindName.value = bound
  inlineBaseUrl.value = inline
  inlineModel.value = typeof vision.model === 'string' ? vision.model : ''
  inlineKeyRef.value = typeof vision.api_key_ref === 'string' ? vision.api_key_ref : ''
  kind.value = bound ? 'bind' : inline ? 'inline' : 'native'
  const list = Array.isArray(body?.providers) ? body.providers : []
  rows.value = list.map((e) => {
    const o = (typeof e === 'object' && e !== null ? e : {}) as Record<string, unknown>
    return {
      name: typeof o.name === 'string' ? o.name : '',
      label: typeof o.label === 'string' ? o.label : '',
      base_url: typeof o.base_url === 'string' ? o.base_url : '',
      model: typeof o.model === 'string' ? o.model : '',
      vendor: typeof o.vendor === 'string' ? o.vendor : '',
      api_key_ref: typeof o.api_key_ref === 'string' ? o.api_key_ref : '',
    }
  })
}

/** 表单当前状态对应的 vision 段（未填字段不写入，避免空串触发 schema 错误） */
function buildVision(): Record<string, unknown> {
  const v: Record<string, unknown> = {
    enabled: enabled.value,
    max_images: maxImages.value ?? VISION_MAX_IMAGES_DEFAULT,
    max_bytes: maxBytes.value ?? VISION_MAX_BYTES_DEFAULT,
  }
  if (enabled.value) {
    if (kind.value === 'bind' && bindName.value) v.provider = bindName.value
    if (kind.value === 'inline') {
      if (inlineBaseUrl.value) v.base_url = inlineBaseUrl.value
      if (inlineModel.value) v.model = inlineModel.value
      if (inlineKeyRef.value) v.api_key_ref = inlineKeyRef.value
    }
  }
  return v
}

function buildProviders(): Array<Record<string, unknown>> {
  return rows.value.map((r) => {
    const o: Record<string, unknown> = { name: r.name, base_url: r.base_url, model: r.model }
    if (r.label) o.label = r.label
    if (r.vendor) o.vendor = r.vendor
    if (r.api_key_ref) o.api_key_ref = r.api_key_ref
    return o
  })
}

/** body 中本组件负责的段（vision + providers）规范化快照 */
function segmentOf(body: Record<string, unknown> | null): string {
  const provider = (body?.provider ?? {}) as Record<string, unknown>
  return canonicalJsonString({ vision: provider.vision ?? null, providers: body?.providers ?? null })
}

let lastWritten = ''
watch(() => props.body, (b) => {
  const seg = segmentOf(b)
  // 外部 JSON 变化（示例插入/手改）且不是本组件刚写入的 → 重载表单；表单编辑中不打扰
  if (seg !== lastWritten) initFromBody(b)
}, { immediate: true })

const providerNames = computed(() => rows.value.map((r) => r.name).filter((n) => n !== ''))
const mainProvider = computed(() => (props.body?.provider ?? {}) as Record<string, unknown>)
const mainModel = computed(() => (typeof mainProvider.value.model === 'string' ? mainProvider.value.model : ''))

/** 实时路由预览：与运行期 resolve_vision_route 同源（含 fail-closed 错误文案） */
const previewRoute = computed<VisionRoute>(() =>
  resolveVisionRoute({ ...mainProvider.value, vision: buildVision() }, buildProviders()),
)

/** 表单不完整提示（选了绑定/内联但未填关键字段 → 实际会按 native 处理，如实说明） */
const incompleteHint = computed<string>(() => {
  if (!enabled.value) return ''
  if (kind.value === 'bind' && !bindName.value) return '未选择视觉 provider：当前声明等价于原生多模态（看图走主模型）。请在下方 providers 列表登记后选择绑定名。'
  if (kind.value === 'inline' && (!inlineBaseUrl.value || !inlineModel.value)) return '内联视觉端点未填完整（base_url 与 model 均必填）：当前声明等价于原生多模态（看图走主模型）。'
  return ''
})

function addRow(): void {
  if (rows.value.length >= MAX_PROVIDERS) {
    ElMessage.warning(`具名 Provider 最多 ${MAX_PROVIDERS} 项（后端 schema maxItems 同源）`)
    return
  }
  rows.value.push(emptyRow())
}

function removeRow(i: number): void {
  rows.value.splice(i, 1)
}

/** 写入配置 body：provider 段合并 vision（保留其余字段），providers 整段替换 */
function apply(): void {
  if (!props.body) {
    ElMessage.warning('当前 JSON 无法解析，请先修正后再写入')
    return
  }
  const vision = buildVision()
  const providers = buildProviders()
  lastWritten = canonicalJsonString({ vision, providers })
  emit('patch', {
    provider: { ...mainProvider.value, vision },
    providers,
  })
  ElMessage.success('vision 声明与 providers 列表已写入配置 body（发布前请通过下方 schema 校验）')
}
</script>

<template>
  <div class="vision-route-editor">
    <el-divider content-position="left">视觉能力声明（provider.vision）与双模型组合</el-divider>
    <el-alert
      v-if="!body"
      type="info"
      :closable="false"
      title="当前 JSON 无法解析，vision 表单暂不可用；请先修正 JSON。"
    />
    <template v-else>
      <el-form label-width="150px" class="vision-form">
        <el-form-item label="支持图片输入">
          <el-switch v-model="enabled" data-test="vision-enabled" />
          <span class="fa-muted vision-hint">
            {{ enabled ? '已声明支持图片输入（请选择下方看图方式）' : '未声明：该模型不支持图片输入，附件仅落盘、回复如实说明未解析' }}
          </span>
        </el-form-item>
        <template v-if="enabled">
          <el-form-item label="看图方式">
            <el-radio-group v-model="kind" data-test="vision-kind">
              <el-radio value="native">原生多模态（主模型）</el-radio>
              <el-radio value="bind">绑定视觉 provider</el-radio>
              <el-radio value="inline">内联视觉端点</el-radio>
            </el-radio-group>
          </el-form-item>
          <el-form-item v-if="kind === 'bind'" label="视觉 provider">
            <el-select
              v-model="bindName"
              filterable
              allow-create
              clearable
              default-first-option
              placeholder="选择下方 providers 中的名字"
              style="width: 320px"
              data-test="vision-bind-name"
            >
              <el-option v-for="n in providerNames" :key="n" :label="n" :value="n" />
            </el-select>
            <span class="fa-muted vision-hint">按 name 绑定 body.providers 条目（1~128 字符）</span>
          </el-form-item>
          <template v-if="kind === 'inline'">
            <el-form-item label="视觉端点 base_url">
              <el-input v-model="inlineBaseUrl" placeholder="http://vl:8001/v1" style="width: 320px" data-test="vision-inline-url" />
            </el-form-item>
            <el-form-item label="视觉模型 model">
              <el-input v-model="inlineModel" placeholder="如 qwen-vl-max" style="width: 320px" data-test="vision-inline-model" />
            </el-form-item>
            <el-form-item label="密钥引用">
              <el-input v-model="inlineKeyRef" placeholder="SecretRef 名称，非明文（缺省回退主模型密钥引用）" style="width: 320px" />
            </el-form-item>
          </template>
        </template>
        <el-form-item label="单条消息最大图片数">
          <el-input-number v-model="maxImages" :min="VISION_MAX_IMAGES_RANGE[0]" :max="VISION_MAX_IMAGES_RANGE[1]" :value-on-clear="VISION_MAX_IMAGES_DEFAULT" data-test="vision-max-images" />
          <span class="fa-muted vision-hint">范围 {{ VISION_MAX_IMAGES_RANGE[0] }}~{{ VISION_MAX_IMAGES_RANGE[1] }}，默认 {{ VISION_MAX_IMAGES_DEFAULT }}</span>
        </el-form-item>
        <el-form-item label="单张大小上限（字节）">
          <el-input-number v-model="maxBytes" :min="VISION_MAX_BYTES_RANGE[0]" :max="VISION_MAX_BYTES_RANGE[1]" :step="1048576" :value-on-clear="VISION_MAX_BYTES_DEFAULT" data-test="vision-max-bytes" />
          <span class="fa-muted vision-hint">{{ formatBytesMiB(maxBytes ?? VISION_MAX_BYTES_DEFAULT) }}（范围 1024~20971520，默认 10 MiB）</span>
        </el-form-item>
      </el-form>

      <div class="providers-block">
        <div class="providers-title">
          具名 Provider 列表（body.providers，双模型绑定目标，≤{{ MAX_PROVIDERS }} 项）
          <el-button size="small" :disabled="rows.length >= MAX_PROVIDERS" data-test="provider-add" @click="addRow">新增 Provider</el-button>
        </div>
        <p class="fa-muted providers-desc">
          每项必填 name / base_url / model；api_key_ref 只填密钥引用名称，明文密钥永不进配置体。
          provider.vision.provider 按 name 绑定这里的视觉 provider。
        </p>
        <el-alert v-if="rows.length === 0" type="info" :closable="false" title="暂无具名 Provider。绑定视觉 provider 前请先在此登记（内联端点方式无需登记）。" />
        <div v-for="(r, i) in rows" :key="i" class="provider-row" data-test="provider-row">
          <el-input v-model="r.name" placeholder="name（必填）" style="width: 120px" data-test="provider-name" />
          <el-input v-model="r.label" placeholder="label（可选）" style="width: 120px" />
          <el-input v-model="r.base_url" placeholder="base_url（必填）" style="width: 200px" data-test="provider-url" />
          <el-input v-model="r.model" placeholder="model（必填）" style="width: 150px" data-test="provider-model" />
          <el-select v-model="r.vendor" clearable placeholder="vendor" style="width: 160px">
            <el-option v-for="v in VENDOR_ENUM" :key="v" :label="v" :value="v" />
          </el-select>
          <el-input v-model="r.api_key_ref" placeholder="api_key_ref（引用）" style="width: 150px" />
          <el-button size="small" type="danger" plain data-test="provider-remove" @click="removeRow(i)">删除</el-button>
        </div>
      </div>

      <el-alert
        v-if="incompleteHint"
        type="warning"
        :closable="false"
        :title="incompleteHint"
        style="margin-top: 8px"
        data-test="vision-incomplete"
      />
      <el-alert
        v-if="previewRoute.error"
        type="error"
        :closable="false"
        style="margin-top: 8px"
        data-test="vision-route-error"
      >
        <template #title>视觉配置无效（运行期 fail-closed，按不支持图片输入处理）</template>
        <div class="fa-mono">{{ previewRoute.error }}</div>
      </el-alert>
      <el-alert
        v-else-if="!previewRoute.enabled"
        type="warning"
        :closable="false"
        style="margin-top: 8px"
        data-test="vision-route-disabled"
      >
        <template #title>{{ TEXT_ONLY_IMAGE_WARNING }}（{{ mainModel || '主模型未填写' }}）</template>
        <div>{{ TEXT_ONLY_IMAGE_NOTE }}</div>
      </el-alert>
      <el-alert
        v-else
        type="success"
        :closable="false"
        style="margin-top: 8px"
        data-test="vision-route-enabled"
      >
        <template #title>
          <el-tag size="small" style="margin-right: 6px">{{ visionModeLabel(previewRoute.mode) }}</el-tag>
          {{ visionRouteSummary(previewRoute) }}
        </template>
        <div v-if="previewRoute.mode === 'delegated'">
          视觉端点：{{ previewRoute.name }} → {{ previewRoute.base_url }}（{{ previewRoute.model }}）；
          对话端点：主模型 {{ mainModel || '未填写' }}。上限：{{ previewRoute.max_images }} 张 / 单张 {{ formatBytesMiB(previewRoute.max_bytes) }}。
        </div>
        <div v-else>上限：{{ previewRoute.max_images }} 张 / 单张 {{ formatBytesMiB(previewRoute.max_bytes) }}。</div>
      </el-alert>

      <el-button type="primary" style="margin-top: 8px" data-test="vision-apply" @click="apply">写入配置 body</el-button>
    </template>
  </div>
</template>

<style scoped lang="scss">
.vision-route-editor {
  margin-top: 12px;
  padding: 8px 12px 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
}
.vision-form { margin-top: 8px; }
.vision-hint { margin-left: 8px; font-size: 12px; }
.providers-block { margin-top: 8px; }
.providers-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-weight: 600;
  margin-bottom: 4px;
}
.providers-desc { margin: 0 0 6px; font-size: 12px; line-height: 1.6; }
.provider-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  padding: 6px 0;
  border-bottom: 1px dashed var(--el-border-color-lighter);

  &:last-child { border-bottom: none; }
}
</style>
