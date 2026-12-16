# Pensieve 微框架

> **保留状态（2026-09）**：基于本框架的页面层已迁移到 `frontend/`
> （Vite + React + TS），旧页面层（views/shell/store/router 等）已退役。
> `js/pensieve/` 信号内核按「可留作内核」保留在仓库中：零 DOM、Node 可测
> （`tests/test-framework.mjs` 守护），留作未来轻量场景的备选；
> 当前前端运行时不使用它。

`js/pensieve/` 是本项目内置的微框架：**零构建、纯 ES Modules、细粒度信号**。
设计目标只有一个——后续加功能的拓展性：新页面 = 一个组件函数 + 一条路由，
导航/样式/卸载回收全部自动。

## 模块地图（依赖单向，禁止反向）

```
js/pensieve/
  signal.js      响应式内核（零 DOM，Node 可测）
  reconcile.js   键控 diff / LIS / class·style 合并（纯函数，Node 可测）
  html.js        h() 细粒度渲染 + bind 系指令 + For/Show
  router.js      hash 路由（matchRoute 纯函数 + createRouter 出口）
  component.js   createComponent / mountApp（作用域 + 样式注入）
  index.js       公共出口（应用只从这里 import）
```

## 信号（signal.js）

```js
import { createSignal, computed, effect, batch, createScope, onCleanup } from './pensieve/index.js';

const [count, setCount] = createSignal(0);
count();          // 读（建立依赖）
count.peek();     // 静读（不建立依赖）
count.set(1);     // 写（访问器糖：read 自带 .set/.peek）

const double = computed(() => count() * 2);   // 惰性派生；值不变拦截传播
effect(() => console.log(double()));          // 自动依赖追踪；随作用域卸载停止

batch(() => { setCount(1); setCount(2); });   // 批处理：effect 只刷一次
const scope = createScope();                  // 作用域：dispose 统一回收内部 effect
scope.run(() => effect(() => count()));       // scope.dispose() 后全部停止
onCleanup(() => {});                          // 当前作用域/effect 的清理钩子
```

语义要点：批外写入**同步刷**（写后立即可读新值，Solid 风格）；computed 链
值未变化不向下传播；effect 重跑前先解除旧依赖（动态依赖正确）并执行上轮
`onCleanup`。

## 渲染（html.js）

```js
import { h, For, Show, bindValue, bind, bindChecked, ref } from './pensieve/index.js';

h('button', {
  class: 'primary',                 // 字符串/数组/{cls:bool} 合并；接受信号
  '?disabled': running,             // 布尔 attribute；接受信号
  onClick: () => save(),            // 事件（onCleanup 自动解绑）
  bind: bindValue(title),           // 双向绑定（焦点保护：输入中不回写）
}, '保存', computed(() => `（${count()}）`));   // 子节点接受信号 → 就地文本更新
```

- **子节点**：string / number / signal（注释锚点 + 就地文本更新）/ Node / 数组。
- **props**：`on*` 事件、`$prop` property、`?attr` 布尔、class/style 合并、
  其余 attribute；值是信号时自动 `effect` 细粒度更新。
- **For({ each, by, children })**：keyed 列表。每条目独立作用域 + item/index
  信号——增删只动对应条目，重排只移动节点；条目内 effect 随条目卸载回收。
- **Show({ when, children })**：条件挂载；隐藏时子作用域整体 dispose。
- **bind(signal, { event, prop, get, set })** 系指令：`bindValue`（文本/数字）、
  `bindChecked`（勾选）；信号变化回写 DOM 时跳过聚焦中的输入框。

## 路由（router.js）

```js
import { createRouter } from './pensieve/index.js';

const routes = [
  { path: '/label', component: LabelPage, title: '决策标注台', nav: true },
  { path: '/case/:id', component: CasePage, title: '案例详情' },
];
const router = createRouter({ routes, fallback: routes[0] });
router.route();          // { route, params, path } 响应式
router.navigate('/label');
router.outlet(container); // 出口：路由变化时子作用域重挂载，旧作用域整体回收
```

- `matchRoute(routes, path)` 是纯函数（Node 可测），`:param` 捕获 + 解码。
- **navigate 同步更新路由信号**（不等 hashchange），消除「同步 effect 在旧
  实例消费、异步重挂载又吞掉」的时序窗口；hashchange 仅兜底外部变更。
- 出口带**同路由同参数跳过重挂载**守卫（`mountedKey`），避免无谓重建。

## 组件（component.js）

```js
import { createComponent, mountApp } from './pensieve/index.js';

export const LabelPage = createComponent({
  styles: ['css/views/label.css'],           // 按 href 去重注入
  setup() { /* 子作用域：effect/onCleanup 随卸载回收 */ },
});
mountApp(App, document.getElementById('app'));
```

## 新增一个功能页面（三步）

1. `js/views/feature.js`：`export function FeaturePage() { return h(...) }`
   （字段用 `createSignal`，列表用 `For`，条件用 `Show`，表单用 `bindValue`）。
2. `js/router.js` 路由表加一条 `{ path: '/feature', component: FeaturePage,
   title: '功能名', nav: true }` —— 导航 tab 自动出现。
3. 样式（可选）放 `css/views/feature.css` 并登记进 `sw.js` 的 SHELL
   （`tests/test-core.mjs` 会强制校验覆盖）。

## 纪律（测试守护）

- `js/pensieve/signal.js`、`reconcile.js`、`router.js`、`component.js`、`html.js`
  **顶层零 DOM**——`tests/test-core.mjs` 在 Node 里 import 全部模块强制这条。
- 信号内核与键控 diff 的行为契约在 `tests/test-framework.mjs`
  （信号图/批处理/computed 链/作用域/清理/键控 diff/LIS）。
- 修改任何 `js/**`、`css/**` 内容后：同步登记 `sw.js` SHELL 并 **升级 CACHE
  版本号**（`pensieve-shell-vN`），否则客户端拿到旧代缓存。
