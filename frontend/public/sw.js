// 旧 PWA 退役开关：旧版页面层已迁移到 React SPA（无 Service Worker）。
// 本文件占用原注册位：浏览器导航时的更新检查会拿到新内容并安装，
// activate 时清空全部历史缓存并注销自身——老客户端最多两次刷新即回到新前端。
self.addEventListener('install', (event) => {
  // waitUntil 绑定 install 生命周期：保证 skipWaiting 完成前 worker 不被提前终止。
  event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    (async () => {
      try {
        // 只删本应用历史版本留下的缓存：旧缓存名以 legacy-pensieve- 开头。
        // 无差别清空同源全部缓存会连别的应用/扩展的缓存一起删掉。
        // allSettled：单个缓存删除失败不阻断其余清理。
        const names = await caches.keys();
        const owned = names.filter((name) => name.startsWith('legacy-pensieve-'));
        await Promise.allSettled(owned.map((name) => caches.delete(name)));
      } finally {
        // 无论清理是否成功都要注销，避免老客户端一直停留在过期资源上。
        await self.registration.unregister();
      }
    })(),
  );
});
