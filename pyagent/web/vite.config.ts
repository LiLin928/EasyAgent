import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 前端打包产物（dist/）由 pyagent.server 静态服务提供。
export default defineConfig({
  plugins: [vue()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:8000',
    },
  },
})
