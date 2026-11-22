import { fileURLToPath, URL } from 'node:url'
import { existsSync, rmSync } from 'node:fs'
import { defineConfig } from 'vitest/config'
import type { Plugin } from 'vite'
import vue from '@vitejs/plugin-vue'
import { collectBuildMeta, writeBuildMeta } from './scripts/build-meta'

/**
 * N-m1：public/mockServiceWorker.js 会被 vite build 原样复制进 dist/ 根目录。
 * 生产构建（apply:'build'）在 closeBundle 阶段剔除它，使「生产包无 MSW」严格成立
 * （MSW 运行时代码本就不进 bundle，useMock() 在 PROD 硬 false；此处补齐 worker 脚本残留）。
 * dev 不受影响（apply:'build' 不生效），Mock 演示仍可注册 worker。
 */
function stripMockServiceWorker(): Plugin {
  return {
    name: 'strip-mock-service-worker',
    apply: 'build',
    closeBundle() {
      const f = fileURLToPath(new URL('./dist/mockServiceWorker.js', import.meta.url))
      if (existsSync(f)) rmSync(f)
    },
  }
}

/**
 * O-3：构建版本戳。closeBundle 阶段生成 dist/build-meta.json
 * （commit hash + 分支 + dirty + 构建时间），部署后可反查产物版本。
 * 仅 node 内置模块，无新依赖；git 不可用时降级 'unknown'，不阻断构建。
 */
function buildMetaStamp(): Plugin {
  return {
    name: 'build-meta-stamp',
    apply: 'build',
    closeBundle() {
      const root = fileURLToPath(new URL('.', import.meta.url))
      const dist = fileURLToPath(new URL('./dist', import.meta.url))
      writeBuildMeta(dist, collectBuildMeta(root))
    },
  }
}

export default defineConfig({
  plugins: [vue(), stripMockServiceWorker(), buildMetaStamp()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  server: {
    port: 5173,
    strictPort: true,
  },
  build: {
    target: 'es2022',
    // MINOR-5：不再用 1600 阈值掩盖大 chunk 告警（恢复默认 500）；
    // element-plus 已经 manualChunks 独立拆分便于缓存，按需引入为后续优化项。
    chunkSizeWarningLimit: 500,
    rollupOptions: {
      output: {
        manualChunks: {
          'element-plus': ['element-plus', '@element-plus/icons-vue'],
          vendor: ['vue', 'vue-router', 'pinia', 'axios'],
        },
      },
    },
  },
  test: {
    environment: 'node',
    include: ['tests/**/*.test.ts'],
    globals: false,
    restoreMocks: true,
    testTimeout: 20000,
  },
})