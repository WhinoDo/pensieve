import react from '@vitejs/plugin-react';
import { resolve } from 'node:path';
import { defineConfig, type Plugin } from 'vite';
import { katexWoff2Only } from './vite.katex-woff2';

/**
 * 零依赖单文件内联插件：把构建产出的 JS/CSS 直接内联进单个 HTML 文档，
 * 满足 Antigravity 与 Codex MCP App 沙箱 iframe 默认 CSP（default-src 'none'）。
 */
function inlineSingleFileHtml(): Plugin {
  return {
    name: 'pensieve-inline-single-file',
    apply: 'build',
    enforce: 'post',
    generateBundle(_options, bundle) {
      let htmlKey: string | null = null;
      const jsChunks: Array<{ key: string; code: string }> = [];
      const cssAssets: Array<{ key: string; source: string }> = [];

      for (const [key, output] of Object.entries(bundle)) {
        if (output.type === 'asset' && key.endsWith('.html')) {
          htmlKey = key;
        } else if (output.type === 'chunk' && key.endsWith('.js')) {
          jsChunks.push({ key, code: output.code });
        } else if (output.type === 'asset' && key.endsWith('.css')) {
          const raw = typeof output.source === 'string'
            ? output.source
            : new TextDecoder().decode(output.source);
          cssAssets.push({ key, source: raw });
        }
      }

      if (!htmlKey) return;
      const htmlAsset = bundle[htmlKey];
      if (!htmlAsset || htmlAsset.type !== 'asset') return;

      let html = typeof htmlAsset.source === 'string'
        ? htmlAsset.source
        : new TextDecoder().decode(htmlAsset.source);

      for (const css of cssAssets) {
        const escapedName = css.key.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        html = html.replace(
          new RegExp(`<link[^>]*href="[^"]*${escapedName}"[^>]*>`, 'i'),
          '',
        );
        html = html.replace('</head>', () => `<style>${css.source}</style></head>`);
        delete bundle[css.key];
      }

      for (const chunk of jsChunks) {
        const escapedName = chunk.key.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        // 关闭预加载并清理 Rollup 内联后残留的 __VITE_PRELOAD__ 占位符，避免沙箱内报 ReferenceError。
        const cleanedCode = chunk.code.replaceAll('__VITE_PRELOAD__', 'void 0');
        const safeCode = cleanedCode.replace(/<\/script/gi, '<\\/script');
        html = html.replace(
          new RegExp(`<script[^>]*src="[^"]*${escapedName}"[^>]*>\\s*</script>`, 'i'),
          '',
        );
        html = html.replace('</body>', () => `<script type="module">${safeCode}</script></body>`);
        delete bundle[chunk.key];
      }

      // 将输出重命名为 pensieve-app.html
      delete bundle[htmlKey];
      this.emitFile({
        type: 'asset',
        fileName: 'pensieve-app.html',
        source: html,
      });
    },
  };
}

export default defineConfig({
  root: resolve(__dirname, 'src/mcp-app'),
  base: './',
  plugins: [katexWoff2Only(), react(), inlineSingleFileHtml()],
  build: {
    outDir: resolve(__dirname, '../tools/mcp-app'),
    emptyOutDir: true,
    modulePreload: false,
    assetsInlineLimit: 100_000_000,
    cssCodeSplit: false,
    rollupOptions: {
      input: resolve(__dirname, 'src/mcp-app/index.html'),
      output: {
        inlineDynamicImports: true,
      },
    },
  },
});
