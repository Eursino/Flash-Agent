/**
 * 应用入口。
 * Mock 模式（VITE_USE_MOCK / 未配置 VITE_API_BASE_URL）下先启动 MSW 再挂载应用；
 * 真实后端模式下 Mock 代码不会被打包进主 chunk（动态 import）。
 */
import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import 'element-plus/dist/index.css'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import App from './App.vue'
import router from './router'
import { useMock } from './api/client'
import './styles/index.scss'

async function bootstrap(): Promise<void> {
  if (useMock()) {
    const { startMock } = await import('./mocks/browser')
    await startMock()
  }
  const app = createApp(App)
  app.use(createPinia())
  app.use(router)
  app.use(ElementPlus, { locale: zhCn })
  for (const [name, component] of Object.entries(ElementPlusIconsVue)) {
    app.component(name, component)
  }
  app.mount('#app')
}

void bootstrap()