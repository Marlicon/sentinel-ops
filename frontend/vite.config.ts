import { fileURLToPath, URL } from 'node:url'

import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  // pdfjs-dist v4 自带 ESM 产物与 worker，不要交给依赖预构建改写。
  // worker 在 ClausePagePreview.vue 里用 `pdfjs-dist/build/pdf.worker.min.mjs?url` 导入，
  // dev 下解析为 /@fs/... 下的真实文件，build 下产出带哈希的 worker 资源。
  optimizeDeps: {
    exclude: ['pdfjs-dist'],
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        // E2E 等隔离环境可用 VITE_API_PROXY_TARGET 指向临时后端；默认仍为开发后端。
        target: process.env.VITE_API_PROXY_TARGET || 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
})
