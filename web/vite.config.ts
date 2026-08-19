import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// `npm run build` writes to web/dist, which is what `tracker serve` mounts. In dev the
// API runs separately (`tracker serve --port 8000`) and is proxied here, so the browser
// still sees one origin and no CORS configuration is needed anywhere.
export default defineConfig({
  plugins: [react()],
  build: { outDir: 'dist', emptyOutDir: true },
  server: { proxy: { '/api': 'http://127.0.0.1:8000' } },
})
