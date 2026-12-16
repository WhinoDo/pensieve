'use strict';
/* Pensieve 微框架 · DOM 层（h() 细粒度渲染）。
 * h(tag, props, ...children)：直接建 DOM；信号子节点/属性由 effect 细粒度更新，
 * 不做整树 diff。所有 effect 与监听绑定到挂载时所在作用域，卸载统一回收。
 *
 * props 约定：
 *   onClick/onInput…        → 事件（onCleanup 自动解绑）
 *   $value / $checked / …   → property（$ 前缀）
 *   ?hidden / ?disabled     → 布尔 attribute（? 前缀）
 *   class / style           → reconcile 的合并规则，接受信号
 *   bind=… / ref=…          → 指令（见下方导出）
 *   其余                    → attribute（接受信号）
 * children：string | number | signal | Node | 数组 | null/布尔（跳过） */

import { effect, untrack, createSignal, createScope, getScope } from './signal.js';
import { classifyProp, eventOf, propOf, classParts, styleParts, diffKeys, movesFor } from './reconcile.js';

const isSignal = (value) => typeof value === 'function' && value.peek !== undefined;
const isDirective = (value) => !!(value && typeof value === 'object' && value.__pensieve);

export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  // 挂载作用域：监听器清理挂这里（随路由卸载回收），
  // 而非当时的 active effect——否则宿主 effect 任意重跑都会成批拆掉监听。
  const scope = getScope();
  const refs = []; // ref 回调延后到 children 全部挂载后执行，避免查子节点时只见空元素
  if (props) applyProps(el, props, scope, refs);
  for (const child of children) appendChild(el, child);
  for (const fn of refs) fn(el);
  return el;
}

function applyProps(el, props, scope, refs) {
  for (const [name, raw] of Object.entries(props)) {
    if (isDirective(raw)) {
      applyDirective(el, raw, scope, refs);
      continue;
    }
    const kind = classifyProp(name);
    if (kind === 'event') {
      const type = eventOf(name);
      el.addEventListener(type, raw);
      // 无作用域（顶层装配）时随页面生灭；有作用域则随路由卸载回收
      scope?.onCleanup(() => el.removeEventListener(type, raw));
      continue;
    }
    if (kind === 'prop') {
      const prop = propOf(name);
      if (isSignal(raw)) effect(() => { el[prop] = raw(); });
      else el[prop] = raw;
      continue;
    }
    if (name === 'class') {
      if (isSignal(raw)) effect(() => { el.className = classParts(raw()); });
      else el.className = classParts(raw);
      continue;
    }
    if (name === 'style') {
      if (isSignal(raw)) effect(() => { el.style.cssText = styleParts(raw()); });
      else el.style.cssText = styleParts(raw);
      continue;
    }
    if (name.startsWith('?')) {
      const attr = name.slice(1);
      const apply = (value) => (value ? el.setAttribute(attr, '') : el.removeAttribute(attr));
      if (isSignal(raw)) effect(() => apply(raw()));
      else apply(raw);
      continue;
    }
    if (isSignal(raw)) effect(() => setAttr(el, name, raw()));
    else setAttr(el, name, raw);
  }
}

function setAttr(el, name, value) {
  if (value === null || value === undefined || value === false) el.removeAttribute(name);
  else el.setAttribute(name, value === true ? '' : String(value));
}

function applyDirective(el, directive, scope, refs) {
  if (directive.__pensieve === 'ref') {
    refs.push(directive.fn);
    return;
  }
  if (directive.__pensieve === 'bind') {
    const { signal, event, prop, get, set } = directive;
    // get：DOM 值 → 信号值；set：信号值 → DOM 值。两个方向各走各的转换器，
    // 写回 DOM 的响应式路径也必须经过 set，否则不对称转换器（如 bindValue 的
    // Number/String）会漏掉，DOM 与 signal 状态发散。
    const handler = () => signal.set(get(el[prop]));
    el[prop] = set(untrack(signal));
    el.addEventListener(event, handler);
    effect(() => {
      const dom = set(signal());
      // 焦点在输入框内时不回写，避免打断输入
      if (el[prop] !== dom && document.activeElement !== el) el[prop] = dom;
    });
    scope?.onCleanup(() => el.removeEventListener(event, handler));
  }
}

function appendChild(el, child) {
  if (child === null || child === undefined || child === false || child === true) return;
  if (Array.isArray(child)) {
    for (const item of child) appendChild(el, item);
    return;
  }
  if (isSignal(child)) {
    mountText(el, child);
    return;
  }
  if (typeof child === 'object' && child.nodeType) {
    el.append(child);
    return;
  }
  el.append(document.createTextNode(String(child)));
}

/* 信号文本：注释锚点 + 就地更新的文本节点 */
function mountText(el, signal) {
  const anchor = document.createComment('pensieve-t');
  let node = null;
  el.append(anchor);
  effect(() => {
    const value = signal();
    const text = value === null || value === undefined ? '' : String(value);
    if (node) node.data = text;
    else {
      node = document.createTextNode(text);
      anchor.after(node);
    }
  });
}

/* ——— 双向绑定与指令 ——— */

/** bind(signal, { event, prop, get, set })：输入类元素双向绑定。
 * get：DOM 值 → 信号值；set：信号值 → DOM 值。 */
export function bind(signal, { event = 'input', prop = 'value', get = (v) => v, set = (v) => v } = {}) {
  return { __pensieve: 'bind', signal, event, prop, get, set };
}

export function bindChecked(signal) {
  return bind(signal, { event: 'change', prop: 'checked', get: Boolean, set: (v) => !!v });
}

/** bindValue(signal, { number })：文本/数字输入快捷方式。 */
export function bindValue(signal, { number = false } = {}) {
  return bind(signal, number
    ? { get: (v) => (v === '' ? '' : Number(v)), set: (v) => (v === null || v === undefined ? '' : String(v)) }
    : {});
}

export const ref = (fn) => ({ __pensieve: 'ref', fn });

/** Show({ when, children })：条件挂载。when 为假时清空并回收子作用域，
 * 为真时在子作用域里挂载 children() 的节点——effect 随条件切换统一生死。 */
export function Show({ when, children }) {
  const start = document.createComment('pensieve-show');
  const end = document.createComment('/pensieve-show');
  const fragment = document.createDocumentFragment();
  fragment.append(start, end);
  let child = null;
  effect(() => {
    const visible = typeof when === 'function' ? when() : when;
    if (child) {
      child.dispose();
      child = null;
    }
    for (let node = start.nextSibling; node && node !== end; ) {
      const next = node.nextSibling;
      node.remove();
      node = next;
    }
    if (visible) {
      child = createScope();
      child.run(() => {
        const node = children();
        if (node) end.parentNode.insertBefore(node, end);
      });
    }
  });
  return fragment;
}

/* ——— keyed 列表 ——— */

/** For({ each, by, children })：
 * each: () => items（信号读函数）；by: (item, index) => key；
 * children: (item: () => item, index: () => number) => Node。
 * 每个条目独立作用域 + item/index 信号：diffKeys/movesFor 计算最小变更集——
 * 增删只动对应条目，重排只移动 LIS 之外的节点，就位的节点不做任何 DOM 操作。 */
export function For({ each, by, children }) {
  const start = document.createComment('pensieve-for');
  const end = document.createComment('/pensieve-for');
  const fragment = document.createDocumentFragment();
  fragment.append(start, end);
  const views = new Map(); // key → view
  let prevKeys = [];       // 上次渲染的键序（diffKeys/movesFor 的 prev 输入）
  effect(() => {
    const items = each() || [];
    const keys = items.map((item, index) => by(item, index));
    // 重复 key 在此抛错；add/remove/moves 即最小变更集
    const { add, remove } = diffKeys(prevKeys, keys);
    const moves = movesFor(prevKeys, keys);
    // 1) 移除消失的条目（dispose 其作用域，联动回收内部 effect）
    for (const { key } of remove) {
      const view = views.get(key);
      view.scope.dispose();
      for (const node of view.nodes) node.remove();
      views.delete(key);
    }
    // 2) 新增条目建视图；已有条目的 item/index 信号在第 3 步统一同步
    for (const { key, index } of add) views.set(key, createView(items[index], index, children));
    // 3) 重排：从后往前以 anchor 定位，只移动 LIS 之外的键——未变的节点零 DOM 操作
    const moved = new Set(moves.map((m) => m.key));
    const added = new Set(add.map((a) => a.key));
    let anchor = end;
    for (let i = keys.length - 1; i >= 0; i--) {
      const key = keys[i];
      const view = views.get(key);
      if (!added.has(key)) {
        view.setItem(items[i]);
        view.setIndex(i);
      }
      if (added.has(key) || moved.has(key)) {
        for (const node of view.nodes) anchor.parentNode.insertBefore(node, anchor);
      }
      if (view.nodes.length > 0) anchor = view.nodes[0];
    }
    prevKeys = keys;
  });
  return fragment;
}

function createView(item, index, children) {
  const scope = createScope();
  const [itemRead, setItem] = createSignal(item);
  const [indexRead, setIndex] = createSignal(index);
  let nodes = [];
  scope.run(() => {
    const node = children(itemRead, indexRead);
    // 条件渲染可能返回 null/undefined：视为空视图；fragment（nodeType 11）摊平为子节点
    if (node && node.nodeType === 11) nodes = [...node.childNodes];
    else if (node) nodes = [node];
  });
  return { scope, setItem, setIndex, nodes };
}
