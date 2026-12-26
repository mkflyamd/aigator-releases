import { defineConfig, type ProxyOptions } from 'vite';

// With AIGATOR_URL set, `/api` and `/static` go to that AI Gator backend. The backend only
// accepts changes from its own page, so the proxy presents the request as same-origin.
const target = process.env.AIGATOR_URL?.replace(/\/+$/, '');
const toBackend: ProxyOptions | undefined = target
  ? {
      target,
      changeOrigin: true,
      configure: (proxy) => proxy.on('proxyReq', (request) => request.setHeader('origin', target)),
    }
  : undefined;

export default defineConfig({
  define: { 'import.meta.env.VITE_AIGATOR': JSON.stringify(target ? '1' : '') },
  server: {
    host: '127.0.0.1',
    proxy: toBackend ? { '/api': toBackend, '/static': toBackend } : undefined,
  },
});
