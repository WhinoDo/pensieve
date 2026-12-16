'use strict';
/* Pensieve 微框架 · 组件与挂载。
 * createComponent({ styles, setup })：setup 在子作用域内执行——
 * effect / onCleanup 随组件卸载统一回收；styles 为 css 路径，按 href 去重注入。
 * mountApp(component, container)：根作用域挂载，返回 { dispose }。 */

import { createScope } from './signal.js';

const injectedStyles = new Map();

export function createComponent({ styles = [], setup }) {
  // styles 是静态声明：组件创建时注入一次即可，无需每次挂载都跑一遍去重
  for (const href of styles) injectStyle(href);
  const component = (props = {}) => {
    const scope = createScope();
    let node = null;
    try {
      scope.run(() => {
        node = setup(props);
      });
    } catch (error) {
      // setup 失败也要回收已建作用域（内部 effect / 清理函数），否则异常路径上泄漏
      scope.dispose();
      throw error;
    }
    return node;
  };
  return component;
}

/** 释放指定地址的注入样式（移除 <link> 并忘记该地址）。
 *  未注入过的地址静默忽略。调用方在组件真正不再使用该样式时调用。 */
export function releaseStyles(hrefs) {
  for (const raw of Array.isArray(hrefs) ? hrefs : [hrefs]) {
    const key = normalizeStyleHref(raw);
    const entry = injectedStyles.get(key);
    if (!entry) continue;
    entry.link.remove();
    injectedStyles.delete(key);
  }
}

/** 按 WHATWG URL 规则规范化样式地址，作为去重与查找的 key。 */
function normalizeStyleHref(href) {
  return String(href)
    .replace(/[\t\n\r]/g, '')                  // 中间的 tab/换行被整体删除
    .replace(/^[\u0000-\u0020]+|[\u0000-\u0020]+$/g, '');  // 首尾 C0 控制符与空格
}

function injectStyle(href) {
  // 校验前必须规范化：浏览器解析 URL 时会剥掉首尾的 C0 控制符与空格、并删除
  // 内部 tab/换行，所以 "\tjavascript:..." 在浏览器眼里就是 javascript:...。
  // 直接对原始串做 scheme 判断会被前导空白/控制符绕过。
  // 校验前必须按 WHATWG URL 规则规范化，否则前导控制符/空白可绕过 scheme 判断：
  // 浏览器会剥掉首尾的 C0 控制符与空格、并删除中间的 tab/换行，
  // 所以 "\tjavascript:..." 在浏览器眼里就是 "javascript:..."。
  const normalized = normalizeStyleHref(href);
  if (injectedStyles.has(normalized)) return;
  // 仅允许相对路径与 http(s) 绝对地址：拦截协议相对（//host）与其他 scheme，
  // 防止非字面量来源注入外链样式（CSS 窃取 / 页面伪装）
  if (normalized.startsWith('//') || (/^[a-z][a-z0-9+.-]*:/i.test(normalized) && !/^https?:/i.test(normalized))) {
    throw new Error(`pensieve: 不支持的样式地址：${href}`);
  }
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = normalized;
  document.head.append(link);
  injectedStyles.set(normalized, { link });
}

export function mountApp(component, container) {
  // 容器缺省快速失败：比深处抛 "replaceChildren of null" 更可诊断
  if (!container || typeof container.replaceChildren !== 'function') {
    throw new Error('mountApp 需要一个支持 replaceChildren 的 DOM 容器');
  }
  const root = createScope();
  root.run(() => {
    const node = typeof component === 'function' ? component() : component;
    if (node) container.replaceChildren(node);
  });
  return {
    dispose: () => {
      root.dispose();
      // 卸载同时清掉容器内残留 DOM，避免 mount/dispose/mount 循环里旧子树滞留
      container.replaceChildren();
    },
  };
}
