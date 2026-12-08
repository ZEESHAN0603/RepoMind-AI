import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import { fileURLToPath, URL } from 'node:url';
import { defineConfig } from 'vite';

export default defineConfig(() => {
  return {
    plugins: [react(), tailwindcss()],
    resolve: {
      alias: {
        '@': fileURLToPath(new URL('./src', import.meta.url)),
      },
    },
    build: {
      rolldownOptions: {
        output: {
          codeSplitting: {
            groups: [
              {
                name: 'react-vendor',
                test: /[\\/]node_modules[\\/](react|react-dom|react-router-dom)[\\/]/,
              },
              {
                name: 'query-vendor',
                test: /[\\/]node_modules[\\/]@tanstack[\\/]/,
              },
              {
                name: 'flow-vendor',
                test: /[\\/]node_modules[\\/]@xyflow[\\/]/,
              },
              {
                name: 'markdown-vendor',
                test: /[\\/]node_modules[\\/](react-markdown|remark-gfm|unified|remark-|rehype-|mdast-|hast-|micromark)[\\/]/,
              },
            ],
          },
        },
      },
    },
    server: {
      proxy: {
        '/api': {
          target: 'http://127.0.0.1:8000',
          changeOrigin: true,
          secure: false,
        },
      },
      // HMR is disabled in AI Studio via DISABLE_HMR env var.
      // Do not modify—file watching is disabled to prevent flickering during agent edits.
      hmr: process.env.DISABLE_HMR !== 'true',
      // Disable file watching when DISABLE_HMR is true to save CPU during agent edits.
      watch: process.env.DISABLE_HMR === 'true' ? null : {},
    },
  };
});
