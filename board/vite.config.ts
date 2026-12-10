/// <reference types="vitest/config" />
import react from '@vitejs/plugin-react'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'

const root = fileURLToPath(new URL('./src/client', import.meta.url))

export default defineConfig({
  plugins: [react()],
  root,
  // Relative asset URLs: the page is served at /b/<id> and, through the LAW API, at /draw-board/b/<id>.
  base: './',
  build: { chunkSizeWarningLimit: 4096, outDir: fileURLToPath(new URL('./dist/client', import.meta.url)), emptyOutDir: true },
  optimizeDeps: { exclude: ['@tldraw/assets'] },
  test: { root: fileURLToPath(new URL('.', import.meta.url)), include: ['test/**/*.test.ts'] },
})
