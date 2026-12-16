'use strict';
/* Pensieve 微框架 · 响应式内核（js/pensieve/）。
 * 细粒度信号：自动依赖追踪、微批刷新、作用域统一回收。
 * 约定：本目录零 DOM 依赖、零应用知识——Node 可直接 import 测试。 */

let active = null; // 当前正在执行的订阅者（effect 或 computed）
let scope = null; // 当前作用域
let pending = new Set(); // 待执行的 effect（微批）
let batchDepth = 0;
let flushing = false;

function track(sub, dep) {
  dep.subs.add(sub);
  sub.deps.add(dep);
}

function schedule(effect) {
  if (effect.disposed || pending.has(effect)) return;
  pending.add(effect);
  // 批内或正在刷新时入队等待；批外立即同步刷（写后即可读到新值）
  if (batchDepth === 0 && !flushing) flush();
}

export function flush() {
  if (flushing) return;
  flushing = true;
  try {
    let guard = 0;
    while (pending.size > 0) {
      if (++guard > 10000) {
        pending.clear();
        throw new Error('effect 循环触发超过上限（可能存在自激励循环）');
      }
      const queued = [...pending];
      pending.clear();
      for (const effect of queued) {
        if (!effect.disposed) run(effect);
      }
    }
  } finally {
    flushing = false;
  }
}

function run(sub) {
  // 重新执行前先解除旧依赖；动态依赖（条件分支）因此正确
  for (const dep of sub.deps) dep.subs.delete(sub);
  sub.deps.clear();
  // effect 的清理函数：上次运行注册的 onCleanup 在重跑前执行
  if (sub.cleanups) {
    for (const cleanup of sub.cleanups) cleanup();
    sub.cleanups.length = 0;
  }
  const prevActive = active;
  const prevScope = scope;
  active = sub;
  if (sub.scope) scope = sub.scope;
  try {
    sub.fn();
  } finally {
    active = prevActive;
    scope = prevScope;
  }
}

/* createSignal(初始值) → [read, write]；read/peek 不建立依赖 */
export function createSignal(initial) {
  const sub = { value: initial, subs: new Set() };
  const read = () => {
    if (active) track(active, sub);
    return sub.value;
  };
  read.peek = () => sub.value;
  const write = (next) => {
    if (typeof next === 'function') next = next(sub.value);
    if (Object.is(sub.value, next)) return sub.value;
    sub.value = next;
    propagate(sub.subs);
    return sub.value;
  };
  read.set = write; // 访问器糖：read() 读 / read.set(v) 写 / read.peek() 静读
  return [read, write];
}

/* 依赖传播：把变更沿 subs 向下扩散——computed 标脏并递归，effect 入队。
 * 信号写入与 computed 通知共用此实现（原先两处逐字复制，易发散）。 */
let propagating = 0;
function propagate(subs) {
  // 递归传播无深度护栏会栈溢出：超限直接报错（与 flush 的循环护栏同一思路）
  if (propagating > 1000) throw new Error('computed 传播链超过上限（可能存在循环依赖）');
  propagating += 1;
  try {
    for (const listener of [...subs]) {
      if (listener.kind === 'computed') {
        if (!listener.dirty) {
          listener.dirty = true;
          propagate(listener.subs);
        }
      } else if (!listener.disposed) {
        schedule(listener);
      }
    }
  } finally {
    propagating -= 1;
  }
}

/* computed(fn)：惰性重算的只读派生值；值未变化时拦截向下传播 */
export function computed(fn) {
  const sub = { kind: 'computed', fn, deps: new Set(), subs: new Set(), dirty: true, value: undefined, cleanups: [] };
  const read = () => {
    if (sub.dirty) {
      const prevActive = active;
      active = sub;
      // 与 run() 一致：重算前先解除旧依赖（动态/条件依赖因此能正确释放），
      // 再执行上轮 onCleanup；否则陈旧订阅会让 computed 被不再读取的信号反复打脏
      for (const dep of sub.deps) dep.subs.delete(sub);
      sub.deps.clear();
      for (const cleanup of sub.cleanups) cleanup();
      sub.cleanups.length = 0;
      try {
        const next = fn();
        // 值真正变化才标记：computed 链不会因无效更新而抖动
        if (!Object.is(sub.value, next)) {
          sub.value = next;
        }
        // 求值成功才算干净；在 finally 里重置会让抛错的 computed 永远返回坏值
        sub.dirty = false;
      } finally {
        active = prevActive;
      }
    }
    if (active) track(active, sub);
    return sub.value;
  };
  read.peek = () => sub.value;
  return read;
}

/* batch(fn)：同步批处理，effect 在 fn 返回后统一刷一次 */
export function batch(fn) {
  batchDepth += 1;
  try {
    return fn();
  } finally {
    batchDepth -= 1;
    if (batchDepth === 0) flush();
  }
}

export function untrack(fn) {
  const prevActive = active;
  active = null;
  try {
    return fn();
  } finally {
    active = prevActive;
  }
}

export function createScope(parent = scope) {
  const own = {
    subs: [],
    cleanups: [],
    children: [],
    disposed: false,
    parent,
    run(fn) {
      const prevScope = scope;
      scope = own;
      try {
        return fn();
      } finally {
        scope = prevScope;
      }
    },
    onCleanup(fn) {
      own.cleanups.push(fn);
    },
    dispose() {
      if (own.disposed) return;
      own.disposed = true;
      // 子作用域先收，清理函数后跑（后注册先执行）
      for (const child of own.children) child.dispose();
      for (const sub of own.subs) {
        sub.disposed = true;
        for (const dep of sub.deps) dep.subs.delete(sub);
        sub.deps.clear();
        // 作用域卸载同样要跑 effect 内注册的 onCleanup，否则资源随卸载泄漏
        for (const cleanup of sub.cleanups) cleanup();
        sub.cleanups.length = 0;
      }
      for (const cleanup of [...own.cleanups].reverse()) cleanup();
      own.subs.length = 0;
      own.cleanups.length = 0;
    },
  };
  if (parent) parent.children.push(own);
  return own;
}

export function getScope() {
  return scope;
}

/* effect(fn)：自动依赖追踪；随所在作用域卸载而停止。
 * 返回手动 dispose（同时把 effect 移出待刷队列）。 */
export function effect(fn) {
  const sub = { kind: 'effect', fn, deps: new Set(), disposed: false, scope, cleanups: [] };
  if (scope) scope.subs.push(sub);
  run(sub);
  return () => {
    sub.disposed = true;
    pending.delete(sub);
    for (const dep of sub.deps) dep.subs.delete(sub);
    sub.deps.clear();
    for (const cleanup of sub.cleanups) cleanup();
    sub.cleanups.length = 0;
    // 从所属作用域摘除：已手动停止的 effect 不必随作用域卸载再被遍历
    if (sub.scope) {
      const index = sub.scope.subs.indexOf(sub);
      if (index >= 0) sub.scope.subs.splice(index, 1);
    }
  };
}

/* 在当前作用域（或 effect）注册清理：卸载或重跑前执行 */
export function onCleanup(fn) {
  if (active) {
    // 正常情况下 active 是 effect 或 computed，都带 cleanups；
    // 防御性判空，避免异常载体上抛 TypeError
    if (active.cleanups) active.cleanups.push(fn);
  } else if (scope) {
    scope.onCleanup(fn);
  }
  return fn;
}
