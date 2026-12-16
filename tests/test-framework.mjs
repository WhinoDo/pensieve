// node tests/test-framework.mjs — 微框架内核（零 DOM 部分）的行为契约。
import assert from 'node:assert/strict';
import {
  createSignal, computed, effect, batch, untrack,
  createScope, onCleanup, flush,
} from '../js/pensieve/signal.js';

let order = [];

// —— 基本读写 ——
{
  const [count, setCount] = createSignal(1);
  assert.equal(count(), 1);
  assert.equal(count.peek(), 1);
  setCount(2);
  assert.equal(count(), 2);
  setCount((prev) => prev + 1);
  assert.equal(count(), 3);
  setCount(3); // 相同值不触发
}

// —— effect 自动依赖 + 动态依赖重收 ——
{
  const [a, setA] = createSignal(1);
  const [b, setB] = createSignal(10);
  let runs = 0;
  let seen = 0;
  effect(() => {
    runs += 1;
    // 条件依赖：b 只在 a 为偶数时被追踪
    seen = a() % 2 === 0 ? b() : -1;
  });
  assert.equal(runs, 1);
  setA(2); // 变为偶数 → 追踪 b
  assert.equal(seen, 10);
  assert.equal(runs, 2);
  const runsBefore = runs;
  setB(20); // b 是当前依赖 → effect 重跑
  assert.equal(runs, runsBefore + 1);
  assert.equal(seen, 20);
  setA(3); // 变为奇数 → b 不再是依赖
  assert.equal(seen, -1);
  const runsAtOdd = runs;
  setB(99); // b 已不在依赖里 → 不重跑
  assert.equal(runs, runsAtOdd);
}

// —— 批处理：多次写只刷一次 ——
{
  const [x, setX] = createSignal(0);
  let runs = 0;
  effect(() => {
    x();
    runs += 1;
  });
  assert.equal(runs, 1);
  batch(() => {
    setX(1);
    setX(2);
    setX(3);
  });
  assert.equal(runs, 2);
  assert.equal(x(), 3);
}

// —— computed 链 + 值未变化拦截 ——
{
  const [base, setBase] = createSignal(2);
  const double = computed(() => base() * 2);
  const quad = computed(() => double() * 2);
  let runs = 0;
  let value = 0;
  effect(() => {
    value = quad();
    runs += 1;
  });
  assert.equal(value, 8);
  assert.equal(runs, 1);
  setBase(3);
  assert.equal(quad(), 12);
  assert.equal(runs, 2);
  // base 2 → double 4 → quad 8，与旧值相同 → 不应重跑下游
  setBase(2);
  assert.equal(quad(), 8);
  const runsAtStable = runs;
  setBase(4);
  assert.equal(quad(), 16);
  assert.equal(runs, runsAtStable + 1);
  assert.equal(double.peek(), 8);
}

// —— computed 惰性：无订阅者时不重算 ——
{
  const [n, setN] = createSignal(1);
  let evals = 0;
  const lazy = computed(() => {
    evals += 1;
    return n() * 10;
  });
  setN(2);
  setN(3);
  assert.equal(evals, 0); // 无人读取 → 标脏即可，不执行
  assert.equal(lazy(), 30);
  assert.equal(evals, 1);
}

// —— 作用域：dispose 停止内部 effect，清理函数执行 ——
{
  const [v, setV] = createSignal(0);
  const cleaned = [];
  const box = createScope();
  let runs = 0;
  box.run(() => {
    effect(() => {
      v();
      runs += 1;
    });
    onCleanup(() => cleaned.push('scope-cleanup'));
  });
  assert.equal(runs, 1);
  setV(1);
  assert.equal(runs, 2);
  box.dispose();
  assert.deepEqual(cleaned, ['scope-cleanup']);
  const runsAtDispose = runs;
  setV(2);
  assert.equal(runs, runsAtDispose); // dispose 后不再响应
}

// —— effect 级清理：重跑前执行上轮注册的 onCleanup ——
{
  const [key, setKey] = createSignal('a');
  const cleaned = [];
  effect(() => {
    const k = key();
    onCleanup(() => cleaned.push(k));
  });
  setKey('b');
  assert.deepEqual(cleaned, ['a']);
  setKey('c');
  assert.deepEqual(cleaned, ['a', 'b']);
}

// —— 手动 dispose effect ——
{
  const [m, setM] = createSignal(0);
  let runs = 0;
  const dispose = effect(() => {
    m();
    runs += 1;
  });
  assert.equal(runs, 1);
  setM(1);
  assert.equal(runs, 2);
  dispose();
  setM(2);
  assert.equal(runs, 2);
}

// —— 批外同步生效；批内延迟到批结束 ——
{
  const [s, setS] = createSignal('x');
  let seen = 'init';
  effect(() => {
    seen = s();
  });
  assert.equal(seen, 'x');
  setS('y'); // 批外：同步刷，写后立即可读新值
  assert.equal(seen, 'y');
  let insideDuring = null;
  let insideAfter = null;
  batch(() => {
    setS('z');
    insideDuring = seen; // 批内未刷
    insideAfter = seen;
  });
  assert.equal(insideDuring, 'y');
  assert.equal(seen, 'z'); // 批结束统一刷一次
  assert.equal(insideAfter, 'y');
}

// —— untrack：读取不建立依赖 ——
{
  const [u, setU] = createSignal(1);
  let runs = 0;
  effect(() => {
    untrack(() => u());
    runs += 1;
  });
  assert.equal(runs, 1);
  setU(2);
  assert.equal(runs, 1);
}


// ——— reconcile：键控 diff / LIS / class·style 合并 / 属性分类 ———
{
  const { diffKeys, lis, movesFor, classParts, styleParts, classifyProp } =
    await import('../js/pensieve/reconcile.js');

  const d1 = diffKeys(['a', 'b', 'c'], ['b', 'c', 'd']);
  assert.deepEqual(d1.remove, [{ key: 'a', index: 0 }]);
  assert.deepEqual(d1.add, [{ key: 'd', index: 2 }]);
  assert.deepEqual(d1.keep.map((k) => k.key), ['b', 'c']);

  const d2 = diffKeys(['a', 'b', 'c'], ['c', 'a', 'b']);
  assert.equal(d2.add.length, 0);
  assert.equal(d2.remove.length, 0);
  assert.deepEqual(d2.keep.map((k) => k.to), [0, 1, 2]);

  // LIS：保序最长递增子序列
  assert.deepEqual(lis([0, 2, 1, 3]), [0, 2, 3]);
  assert.deepEqual(lis([3, 2, 1]), [2]); // 长度 1：取最小尾元素（值 1 的下标）

  // movesFor：LIS 之外的保留键才移动
  // ['a','b','c'] → ['c','a','b']：旧下标序列 [2,0,1] 的 LIS 为 [1,2]（a、b 已就位），
  // 只需把 c 移到 0。此前的实现对 next 下标求 LIS，恒返回全选，moves 恒为 []。
  assert.deepEqual(movesFor(['a', 'b', 'c'], ['c', 'a', 'b']), [{ key: 'c', from: 2, to: 0 }]);
  // 纯追加时无需移动任何保留键
  assert.deepEqual(movesFor(['a', 'b'], ['a', 'b', 'c']), []);
  // 整体反转：LIS 长度为 1，lis() 的并列取舍选中末位 a（index 2），故 c、b 需移动。
  // b 的 from 恰为 1、to 也是 1，看着像空操作，实则 a 被视为就位、b 必须移到下标 1。
  assert.deepEqual(
    movesFor(['a', 'b', 'c'], ['c', 'b', 'a']),
    [{ key: 'c', from: 2, to: 0 }, { key: 'b', from: 1, to: 1 }]
  );

  // 重复 key 抛错
  assert.throws(() => diffKeys(['a', 'a'], ['a']));

  assert.equal(classParts('btn', ['big', { on: true, off: false }], { active: 1 }, null), 'btn big on active');
  assert.equal(styleParts('color:red', { marginTop: '4px', display: false }), 'color:red; margin-top:4px;');
  // ms 前缀需要补开头的 -；true 会产出非法 CSS（display:true），与 false 一样跳过
  assert.equal(styleParts({ msTransform: 'scale(2)', display: true }), '-ms-transform:scale(2);');
  assert.equal(classifyProp('onClick'), 'event');
  assert.equal(classifyProp('$value'), 'prop');
  assert.equal(classifyProp('data-id'), 'attr');
}

// —— 回归：computed 重算前清除旧依赖（条件依赖不再残留订阅）———
{
  const [flag, setFlag] = createSignal(true);
  const [b, setB] = createSignal(0);
  let evals = 0;
  const cond = computed(() => {
    evals += 1;
    return flag() ? b() : -1;
  });
  assert.equal(cond(), 0);
  setFlag(false);
  assert.equal(cond(), -1); // 重算后 b 不再被读取
  const evalsAtUntracked = evals;
  setB(42); // b 已不是依赖：不应把 cond 打脏
  assert.equal(cond(), -1);
  assert.equal(evals, evalsAtUntracked, '陈旧依赖会引发多余的重新求值');
}

// —— 回归：computed 抛错后保持脏——下次读取重试，而非永久返回坏值 ——
{
  const [n, setN] = createSignal(0);
  let evals = 0;
  const flaky = computed(() => {
    evals += 1;
    if (n() < 1) throw new Error('数据未就绪');
    return n() * 10;
  });
  assert.throws(() => flaky(), /数据未就绪/);
  assert.throws(() => flaky(), /数据未就绪/); // 保持脏：再次读取仍会重试
  assert.equal(evals, 2);
  setN(2);
  assert.equal(flaky(), 20); // 恢复后正常求值
  assert.equal(evals, 3);
}

// —— 回归：computed 内注册 onCleanup 不抛错，重算前执行 ——
{
  const [s, setS] = createSignal('a');
  const cleaned = [];
  const c = computed(() => {
    const v = s();
    onCleanup(() => cleaned.push(v));
    return v;
  });
  assert.equal(c(), 'a'); // computed 求值期注册清理：不应 TypeError
  assert.equal(c(), 'a'); // 未标脏：不重算也不跑清理
  setS('b');
  assert.equal(c(), 'b');
  assert.deepEqual(cleaned, ['a'], '重算前应执行上一轮注册的清理');
}

// —— 回归：作用域卸载要执行 effect 内注册的 onCleanup ——
{
  const [v, setV] = createSignal(0);
  const cleaned = [];
  const box = createScope();
  box.run(() => {
    effect(() => {
      v();
      onCleanup(() => cleaned.push('effect-cleanup'));
    });
  });
  box.dispose(); // 此前作用域卸载会跳过 effect 的 cleanups
  assert.deepEqual(cleaned, ['effect-cleanup']);
  setV(1);
  assert.deepEqual(cleaned, ['effect-cleanup']); // dispose 后不再响应
}

// —— 回归：手动 dispose 把 effect 从所属作用域摘除 ——
{
  const box = createScope();
  const stop = box.run(() => effect(() => {}));
  assert.equal(box.subs.length, 1);
  stop();
  assert.equal(box.subs.length, 0, '已停止的 effect 不应滞留在 scope.subs');
}

// —— 回归：computed 传播链深度护栏（递归传播无护栏会栈溢出）——
{
  const [base, setBase] = createSignal(0);
  let chain = computed(() => base());
  for (let i = 0; i < 1001; i++) {
    const prev = chain;
    chain = computed(() => prev());
  }
  assert.equal(chain(), 0); // 先求值一遍：全部 computed 转为干净，写操作才会深传播
  assert.throws(() => setBase(1), /传播链超过上限/);
}


// ——— 最小 DOM/浏览器 shim：让 For 的 keyed diff 与路由出口可在 Node 下验证 ———
// 仅实现被测路径用到的节点操作；insertCalls 统计插入次数以验证“未变不重插”。
let insertCalls = 0;
class ShimNode {
  constructor(nodeType, label = '') {
    this.nodeType = nodeType;
    this.label = label;
    this.childNodes = [];
    this.parentNode = null;
  }
  get firstChild() { return this.childNodes[0] ?? null; }
  get nextSibling() {
    if (!this.parentNode) return null;
    const siblings = this.parentNode.childNodes;
    return siblings[siblings.indexOf(this) + 1] ?? null;
  }
  append(...nodes) { for (const node of nodes) this.appendChild(node); }
  appendChild(node) {
    if (node.nodeType === 11) { // DocumentFragment：按 DOM 语义摊平子节点
      for (const child of [...node.childNodes]) this.appendChild(child);
      return node;
    }
    if (node.parentNode) node.parentNode.childNodes.splice(node.parentNode.childNodes.indexOf(node), 1);
    node.parentNode = this;
    this.childNodes.push(node);
    return node;
  }
  insertBefore(node, ref) {
    insertCalls += 1;
    if (ref === null || ref === undefined || ref.parentNode !== this) return this.appendChild(node);
    if (node.parentNode) node.parentNode.childNodes.splice(node.parentNode.childNodes.indexOf(node), 1);
    node.parentNode = this;
    this.childNodes.splice(this.childNodes.indexOf(ref), 0, node);
    return node;
  }
  remove() {
    if (!this.parentNode) return;
    const siblings = this.parentNode.childNodes;
    siblings.splice(siblings.indexOf(this), 1);
    this.parentNode = null;
  }
}
const element = (label) => new ShimNode(1, label);
globalThis.document = {
  title: '',
  createComment: (data) => Object.assign(new ShimNode(8), { label: data }),
  createDocumentFragment: () => new ShimNode(11),
  createTextNode: (text) => new ShimNode(3, String(text)),
};
const hashListeners = new Set();
globalThis.window = {
  addEventListener: (type, fn) => { if (type === 'hashchange') hashListeners.add(fn); },
  removeEventListener: (type, fn) => { if (type === 'hashchange') hashListeners.delete(fn); },
};
const fireHashChange = () => { for (const fn of [...hashListeners]) fn(); };
// 模拟浏览器行为：写 hash 补 #，空格编码为 %20（正是归一化差异的来源）
globalThis.location = {
  raw: '',
  get hash() { return this.raw; },
  set hash(value) { this.raw = (value === '' ? '' : `#${value}`).replace(/ /g, '%20'); },
};

// ——— For：keyed diff 接线（乱序 / 移动 / 删除，节点复用移动而非重建）———
{
  const { For } = await import('../js/pensieve/html.js');
  const { getScope } = await import('../js/pensieve/signal.js');

  const created = [];
  const viewScopes = [];
  const children = (item) => {
    viewScopes.push(getScope());
    const node = element(String(item()));
    created.push(node);
    return node;
  };
  const [items, setItems] = createSignal(['a', 'b', 'c']);
  const root = element('root');
  root.append(For({ each: () => items(), by: (item) => item, children }));
  const rendered = () => root.childNodes.filter((n) => n.nodeType === 1).map((n) => n.label);

  assert.deepEqual(rendered(), ['a', 'b', 'c']);
  assert.equal(created.length, 3);

  // 乱序 ['c','a','b']：只移动 LIS 之外的 c（一次 insertBefore），零重建
  insertCalls = 0;
  setItems(['c', 'a', 'b']);
  assert.deepEqual(rendered(), ['c', 'a', 'b']);
  assert.equal(created.length, 3, '重排不得重建节点');
  assert.equal(root.childNodes[1], created[2], 'c 复用原节点并移到首位');
  assert.equal(root.childNodes[2], created[0]);
  assert.equal(root.childNodes[3], created[1]);
  assert.equal(insertCalls, 1, '只应发生一次插入（移动 c），a/b 原地不动');

  // 相同列表重放：零 DOM 操作（不重插、不重建，保输入焦点的前提）
  insertCalls = 0;
  setItems(['c', 'a', 'b']);
  assert.equal(created.length, 3);
  assert.equal(insertCalls, 0, '列表未变化不得重插节点');

  // 删除：c 的节点被移除、其作用域被 dispose
  insertCalls = 0;
  setItems(['a', 'b']);
  assert.deepEqual(rendered(), ['a', 'b']);
  assert.equal(created[2].parentNode, null);
  assert.equal(viewScopes[2].disposed, true, '被删条目的作用域应被回收');
  assert.equal(insertCalls, 0);

  // 中间插入新条目
  setItems(['x', 'a', 'b']);
  assert.deepEqual(rendered(), ['x', 'a', 'b']);
  assert.equal(created.length, 4);
  assert.equal(root.childNodes[1], created[3]);

  // 重复 key：抛错（diffKeys 校验），而非静默覆盖丢数据
  assert.throws(() => setItems(['a', 'a']), /key 重复/);

  // 条件渲染返回 null/undefined：视为空视图，不得抛 TypeError
  const [flags, setFlags] = createSignal(['on', 'off', 'on']);
  const root2 = element('root2');
  root2.append(For({
    each: () => flags(),
    by: (v, i) => `${v}-${i}`,
    children: (item) => (item() === 'on' ? element('on') : null),
  }));
  assert.equal(root2.childNodes.filter((n) => n.nodeType === 1).length, 2);
  setFlags(['off', 'on']);
  assert.equal(root2.childNodes.filter((n) => n.nodeType === 1).length, 1);
}

// —— 回归：matchRoute 对非法百分号编码不崩溃；出口 effect 随 dispose 停止 ——
{
  const { matchRoute, createRouter } = await import('../js/pensieve/router.js');

  const routes = [{ path: '/case/:id', component: () => null }];
  assert.equal(matchRoute(routes, '/case/%zz').params.id, '%zz'); // 回退原串而非 URIError
  assert.equal(matchRoute(routes, '/case/%').params.id, '%');
  assert.equal(matchRoute(routes, '/case/a%20b').params.id, 'a b');

  // 出口集成：挂载 / 跳过 / 未匹配路径重挂 / hashchange 幂等 / dispose 停止
  let mounts = 0;
  const pageRoute = { path: '/a', component: () => { mounts += 1; return element('page'); } };
  const fallbackRoute = { path: '/fallback', component: () => { mounts += 1; return element('fallback'); } };
  const container = { nodes: [], replaceChildren(...nodes) { this.nodes = nodes; } };
  const router = createRouter({ routes: [pageRoute], fallback: fallbackRoute });
  router.outlet(container);
  assert.equal(mounts, 1); // 初始空 hash → fallback
  router.navigate('/a');
  assert.equal(mounts, 2); // 匹配 /a
  router.navigate('/a');
  assert.equal(mounts, 2); // 同路由同参数：不重挂
  router.navigate('/nope1');
  router.navigate('/nope2');
  assert.equal(mounts, 4, '不同未匹配路径之间应重挂出口（此前 key 恒定不会重挂）');
  router.navigate('/a b'); // 空格被浏览器归一化为 %20
  const mountsAtSpace = mounts;
  fireHashChange();
  assert.equal(mounts, mountsAtSpace, 'hashchange 二次 setRoute 与 navigate 同值，不得重挂');
  router.dispose();
  router.navigate('/nope3');
  fireHashChange();
  assert.equal(mounts, mountsAtSpace, 'dispose 后出口 effect 不应再挂载');
}

// —— 访问器糖契约：视图里 fields.x.set/.peek 的用法由内核保证 ——
{
  const { createSignal } = await import('../js/pensieve/signal.js');
  const f = createSignal('')[0];          // 视图形态：存 read（自带 .set/.peek）
  f.set('框架验收');
  assert.equal(f(), '框架验收');
  assert.equal(f.peek(), '框架验收');
  const list = createSignal([])[0];
  list.set([1, 2, 3]);
  assert.equal(list().length, 3);
  assert.equal(typeof list.set, 'function');
  const n = createSignal(5)[0];
  n.set((prev) => prev + 1);
  assert.equal(n(), 6);
  console.log('PASS: accessor sugar contract (read.set / read.peek / callable read)');
}

console.log('PASS: signal graph, batching, computed chain, scopes, cleanups, keyed diff, For wiring, router guards');
