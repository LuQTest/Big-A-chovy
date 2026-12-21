import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
export default defineConfig({
  base: '/v2/',
  plugins: [vue()],
  build: {
    license: true,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('/node_modules/naive-ui/')) return 'naive'
          if (id.includes('/node_modules/@vue/') || id.includes('/node_modules/vue/')) return 'vue'
        },
      },
    },
  },
})
