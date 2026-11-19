<script setup lang="ts">
/**
 * Secret 值输入（SEC-004）：只写不读回。
 * 组件不接收任何已有明文；展示侧一律使用 masked_value 占位。
 */
withDefaults(
  defineProps<{
    modelValue: string
    placeholder?: string
    disabled?: boolean
  }>(),
  { placeholder: '输入新的密钥值（提交后不可读回）', disabled: false },
)

defineEmits<{ 'update:modelValue': [value: string] }>()
</script>

<template>
  <el-input
    :model-value="modelValue"
    type="password"
    show-password
    autocomplete="new-password"
    :placeholder="placeholder"
    :disabled="disabled"
    @update:model-value="$emit('update:modelValue', $event)"
  />
</template>