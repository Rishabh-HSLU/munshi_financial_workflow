import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import stylex from '@stylexjs/unplugin';

const backendProxy = {
  target: 'http://127.0.0.1:8000',
  changeOrigin: true,
};

export default defineConfig(({ command }) => ({
  base: command === 'build' ? '/app/' : '/',
  plugins: [
    stylex.vite({
      useCSSLayers: true,
      unstable_moduleResolution: {
        type: 'commonJS',
        rootDir: __dirname,
      },
    }),
    react(),
  ],
  server: {
    port: 5173,
    proxy: {
      '/health': backendProxy,
      '/ingest': backendProxy,
      '/detect-entity': backendProxy,
      '/suggest-mappings': backendProxy,
      '/compile': backendProxy,
      '/export': backendProxy,
      '/api': backendProxy,
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    assetsInlineLimit: 0,
  },
}));
