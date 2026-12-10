import path from 'node:path'
import { defineConfig, loadEnv } from 'vite'
import { endpointConfig } from './endpoint-config.mjs'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

export default defineConfig(({ mode }) => ({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: endpointConfig(mode, loadEnv(mode, process.cwd(), 'FLOW_')),
  build: { outDir: 'dist' }
}))
