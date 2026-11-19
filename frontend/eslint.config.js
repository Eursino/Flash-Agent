/**
 * ESLint 9 flat config（M-02：lint 门禁）。
 * 覆盖 TS + Vue SFC；生成文件（api/generated、mockServiceWorker）排除。
 */
import js from '@eslint/js'
import globals from 'globals'
import tseslint from 'typescript-eslint'
import pluginVue from 'eslint-plugin-vue'

export default tseslint.config(
  {
    ignores: [
      'dist/**',
      'node_modules/**',
      'coverage/**',
      'scratch/**',
      'public/mockServiceWorker.js',
      'src/api/generated/**',
      '*.d.ts',
    ],
  },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  ...pluginVue.configs['flat/recommended'],
  {
    files: ['**/*.vue'],
    languageOptions: {
      parserOptions: {
        parser: tseslint.parser,
        extraFileExtensions: ['.vue'],
      },
    },
  },
  {
    files: ['**/*.{ts,tsx,vue,js,mjs}'],
    languageOptions: {
      // 浏览器运行时全局（document/URL/Blob/setTimeout 等），避免 no-undef 误报
      globals: { ...globals.browser },
    },
    rules: {
      // 契约层大量使用 unknown/any 边界（后端自由 dict），允许显式 any 但要求标注
      '@typescript-eslint/no-explicit-any': 'off',
      '@typescript-eslint/no-unused-vars': ['error', { argsIgnorePattern: '^_', varsIgnorePattern: '^_' }],
      '@typescript-eslint/no-empty-object-type': 'off',
      'no-empty': ['error', { allowEmptyCatch: true }],
      // Vue：组件名 PascalCase（开发规范），模板属性顺序不做强制
      'vue/multi-word-component-names': 'off',
      'vue/max-attributes-per-line': 'off',
      'vue/singleline-html-element-content-newline': 'off',
      'vue/html-self-closing': 'off',
      'vue/html-indent': 'off',
      'vue/html-closing-bracket-newline': 'off',
      'vue/attributes-order': 'off',
      'vue/first-attribute-linebreak': 'off',
      // TS 可选 prop（?:）即惯用写法，与 require-default-prop 冲突，关闭
      'vue/require-default-prop': 'off',
    },
  },
  {
    files: ['scripts/**/*.mjs', '*.config.js', '*.config.ts'],
    languageOptions: {
      globals: {
        console: 'readonly',
        process: 'readonly',
      },
    },
  },
)