import type { Plugin } from 'vite';

/**
 * 仅保留 KaTeX CSS 中排首位的现代 .woff2 离线字体，剥离永不命中的 .woff 与 .ttf 退化声明：
 * - 单文件 MCP App 省去 40 个 Base64 冗余字体（~1.09 MB）；
 * - 桌面与 Web 构建产物 dist/assets/ 省去 40 个无用字体文件（~876 KB），保持 100% 离线数学排版。
 */
export function katexWoff2Only(): Plugin {
  return {
    name: 'pensieve-katex-woff2-only',
    enforce: 'pre',
    transform(code, id) {
      const cleanId = id.split('?')[0] ?? '';
      if (!cleanId.includes('katex') || !cleanId.endsWith('.css')) return null;
      const stripped = code.replace(
        /,url\([^)]+\.woff\)\s*format\(["']woff["']\),url\([^)]+\.ttf\)\s*format\(["']truetype["']\)/g,
        '',
      );
      return stripped === code ? null : { code: stripped, map: null };
    },
  };
}
