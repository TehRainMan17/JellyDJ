import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { readFileSync } from 'node:fs'

// The sidebar shows this; package.json is the single source of truth.
const { version } = JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf-8'))

export default defineConfig({
  plugins: [react()],
  define: {
    __APP_VERSION__: JSON.stringify(version),
  },
  server: {
    host: '0.0.0.0',
    port: 3000,
    proxy: {
      '/api': {
        // Override for local development outside Docker, e.g.
        //   JELLYDJ_API_TARGET=http://127.0.0.1:8000 npm run dev
        target: process.env.JELLYDJ_API_TARGET || 'http://backend:8000',
        changeOrigin: true,
      }
    }
  },
  preview: {
    host: '0.0.0.0',
    port: 3000,
  },
  build: {
    outDir: 'dist',
    // Disable the inline modulepreload polyfill script that Vite injects into
    // index.html by default.  The polyfill is only needed for very old browsers
    // (pre-2022 Safari / Firefox) that don't support <link rel="modulepreload">.
    // Disabling it means no inline <script> tag is emitted, which lets us drop
    // 'unsafe-inline' from the script-src CSP directive entirely.
    // Modern browsers (Chrome 66+, Firefox 115+, Safari 17+) are unaffected.
    modulePreload: { polyfill: false },
  }
})
