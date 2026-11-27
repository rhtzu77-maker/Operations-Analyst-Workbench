import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/health': 'http://127.0.0.1:8088',
      '/snapshots': 'http://127.0.0.1:8088',
      '/catalog': 'http://127.0.0.1:8088',
      '/metrics': 'http://127.0.0.1:8088',
      '/queries': 'http://127.0.0.1:8088',
      '/diagnostics': 'http://127.0.0.1:8088',
      '/scenarios': 'http://127.0.0.1:8088',
      '/charts': 'http://127.0.0.1:8088',
      '/runs': 'http://127.0.0.1:8088',
      '/threads': 'http://127.0.0.1:8088',
      '/dashboards': 'http://127.0.0.1:8088',
      '/exports': 'http://127.0.0.1:8088',
      '/artifacts': 'http://127.0.0.1:8088',
      '/tools': 'http://127.0.0.1:8088',
    },
  },
})
