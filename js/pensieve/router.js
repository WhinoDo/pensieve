'use strict';
/* Pensieve 微框架 · 路由（hash 路由 + 参数 + 出口）。
 * matchRoute 是纯函数（Node 可测）；createRouter 绑定 window 事件与出口挂载。
 * 路由表：[{ path: '/label', component, title, nav? }, { path: '/case/:id', … }]
 * hash 形如 '#/case/abc'；空 hash 视为 '/'。 */

import { createSignal, createScope, effect } from './signal.js';

/** matchRoute(routes, path)：返回 { route, params, path } 或 null。纯函数。 */
export function matchRoute(routes, path) {
  const parts = path.split('/').filter(Boolean);
  for (const route of routes) {
    const segments = route.path.split('/').filter(Boolean);
    if (segments.length !== parts.length) continue;
    const params = {};
    let ok = true;
    for (let i = 0; i < segments.length; i++) {
      const segment = segments[i];
      if (segment.startsWith(':')) {
        // 非法百分号编码（如 #/case/%）会让 decodeURIComponent 抛 URIError：
        // 回退原始分段，路由降级继续而不是整个崩溃
        try {
          params[segment.slice(1)] = decodeURIComponent(parts[i]);
        } catch {
          params[segment.slice(1)] = parts[i];
        }
      } else if (segment !== parts[i]) {
        ok = false;
        break;
      }
    }
    if (ok) return { route, params, path };
  }
  return null;
}

/** createRouter({ routes, fallback })：
 * route()：响应式读取当前匹配（{ route, params, path }）；无匹配回退 fallback。
 * navigate(path)：写 location.hash；outlet(container)：出口——路由变化时
 * 在子作用域里重挂载组件，旧作用域与全部 effect 一并回收。 */
export function createRouter({ routes, fallback = null }) {
  const [route, setRoute] = createSignal(resolve(location.hash));
  const onHashChange = () => setRoute(resolve(location.hash));
  window.addEventListener('hashchange', onHashChange);
  // 出口持有的资源：effect 停止器与当前子作用域，dispose 时统一回收
  let stopOutlet = null;
  let child = null;

  function resolve(hash) {
    const path = hash.replace(/^#/, '') || '/';
    return matchRoute(routes, path) || { route: fallback, params: {}, path };
  }

  return {
    route,
    routes,
    navigate(path) {
      // 同步更新路由信号：hashchange 仅兜底外部变更（手动改 hash / 前进后退）。
      // 解析浏览器归一化后的 hash（补 #、百分号编码），保证信号值与 hashchange
      // 二次 setRoute 的值一致，否则同一导航会触发两次不同值的路由信号。
      location.hash = path;
      setRoute(resolve(location.hash));
    },
    outlet(container) {
      if (stopOutlet) stopOutlet();
      let mountedKey = null;
      stopOutlet = effect(() => {
        const current = route();
        // 同路由同参数：不重挂载（避免无谓重建与子作用域信号丢失）。
        // key 计入完整 path：未匹配（含 fallback）路径各自的 path 不同，
        // 否则不同未匹配路径之间不会重挂，fallback 组件一直读到旧的 path/params。
        const key = `${current.route ? current.route.path : 'unmatched'}|${current.path}`;
        if (child && mountedKey === key) return;
        if (child) child.dispose();
        child = null;
        mountedKey = null;
        const next = createScope();
        try {
          next.run(() => {
            const node = current.route
              ? current.route.component({ params: current.params, path: current.path, route: current.route })
              : null;
            if (node) container.replaceChildren(node);
            else container.replaceChildren();
            if (current.route && current.route.title) document.title = `Pensieve · ${current.route.title}`;
          });
        } catch (error) {
          // 组件挂载失败：回收半成品作用域且不记录 key，下次运行可重试，
          // 否则 mountedKey 已记录会让同路由的重挂载永久短路
          next.dispose();
          throw error;
        }
        child = next;
        mountedKey = key;
      });
    },
    dispose() {
      window.removeEventListener('hashchange', onHashChange);
      // 出口 effect 与子作用域一并停止：否则路由信号仍驱动重挂载、订阅泄漏
      if (stopOutlet) stopOutlet();
      if (child) child.dispose();
    },
  };
}
