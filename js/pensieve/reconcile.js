'use strict';
/* Pensieve 微框架 · 键控协调（纯函数，零 DOM，Node 可测）。
 * diffKeys/movesFor 计算 keyed 列表的最小变更集与移动集；html.js 的 For 指令执行它们。 */

/**
 * diffKeys(prevKeys, nextKeys) → { keep, add, remove }
 * - keep: [{ key, from, to }] 保留且位置变化的键（from 为 prev 中的旧下标，to 为 next 中的新下标）。
 *   注意：位置未变的保留键不会进入 keep，keep 不能用来枚举全部保留键。
 * - add:  [{ key, index }]     新增键
 * - remove: [{ key, index }]   移除键（index 为 prev 中的原下标）
 * 约束：prevKeys / nextKeys 内不得有重复键；next 中出现 prev 没有的键视为新增。
 * 执行顺序约定（For 指令负责）：先 remove → 再 add → 最后重排（只移动 LIS 之外的保留键）。
 */
export function diffKeys(prevKeys, nextKeys) {
  const prevIndex = indexMap(prevKeys);
  const nextIndex = indexMap(nextKeys);

  const keep = [];
  const add = [];
  for (const [key, index] of nextIndex) {
    const from = prevIndex.get(key);
    if (from === undefined) {
      add.push({ key, index });
    } else if (from !== index) {
      keep.push({ key, from, to: index });
    }
  }
  const remove = [];
  for (const [key, index] of prevIndex) {
    if (!nextIndex.has(key)) remove.push({ key, index });
  }
  return { keep, add, remove };
}

/* keys → { key: 首次出现的下标 }；重复 key 直接抛错（prev/next 两侧共用同一校验） */
function indexMap(keys) {
  const map = new Map();
  keys.forEach((key, index) => {
    if (map.has(key)) throw new Error(`pensieve: repeat 的 key 重复：${key}`);
    map.set(key, index);
  });
  return map;
}

/**
 * lis(seq) → 最长严格递增子序列的下标序列（保序）。
 * 供 For 优化移动：LIS 中的节点可以不动，其余按下标重排。 */
export function lis(seq) {
  const n = seq.length;
  if (n === 0) return [];
  const tails = []; // tails[k] = 长度 k+1 的 LIS 的最小尾下标
  const prev = new Array(n).fill(-1);
  for (let i = 0; i < n; i++) {
    const x = seq[i];
    let lo = 0;
    let hi = tails.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (seq[tails[mid]] < x) lo = mid + 1;
      else hi = mid;
    }
    if (lo > 0) prev[i] = tails[lo - 1];
    tails[lo] = i;
  }
  const out = [];
  for (let i = tails[tails.length - 1]; i >= 0; i = prev[i]) out.unshift(i);
  return out;
}

/** movesFor(prevKeys, nextKeys)：LIS 优化的移动集——不在 LIS 里的保留键才需要移动。
 *
 * 关键：以保留键在 **prev 中的旧下标** 构成序列求 LIS。若误用 next 中的新下标，
 * 该序列按构造严格递增，LIS 恒为全体，moves 永远是空集（死代码）。
 * 旧下标序列的 LIS 恰好是"相对顺序已正确、无需移动"的那批键。
 */
export function movesFor(prevKeys, nextKeys) {
  const keepKeys = nextKeys.filter((key) => prevKeys.includes(key));
  const fromPositions = keepKeys.map((key) => prevKeys.indexOf(key));
  const stable = new Set(lis(fromPositions));
  const moves = [];
  keepKeys.forEach((key, i) => {
    if (!stable.has(i)) moves.push({ key, from: fromPositions[i], to: nextIndex(nextKeys, key) });
  });
  return moves;
}

function nextIndex(keys, key) {
  return keys.indexOf(key);
}

/** classParts(...parts)：字符串 / 数组 / {cls: bool} 混合合并成 class 字符串。 */
export function classParts(...parts) {
  const out = [];
  for (const part of parts) {
    if (!part) continue;
    if (typeof part === 'string') {
      out.push(part);
    } else if (Array.isArray(part)) {
      const nested = classParts(...part);
      if (nested) out.push(nested);
    } else if (typeof part === 'object') {
      for (const [cls, on] of Object.entries(part)) {
        if (on) out.push(cls);
      }
    } else {
      out.push(String(part));
    }
  }
  return out.join(' ');
}

/** styleParts(...parts)：字符串 / 对象（camelCase → kebab-case）合并成 style 文本。 */
export function styleParts(...parts) {
  const out = [];
  for (const part of parts) {
    if (!part) continue;
    if (typeof part === 'string') {
      out.push(part.endsWith(';') ? part : `${part};`);
    } else if (typeof part === 'object') {
      for (const [key, value] of Object.entries(part)) {
        // 只接受 string/number：true 会产出非法 CSS（display:true），null/false/true 一律跳过
        if (value === null || value === undefined || value === false || value === true) continue;
        // 驼峰 → kebab；ms 前缀需补开头的 -（msTransform → -ms-transform）
        const prop = key.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`);
        out.push(`${prop.startsWith('ms-') ? `-${prop}` : prop}:${value};`);
      }
    }
  }
  return out.join(' ');
}

/** classifyProp(name) → 'event' | 'prop' | 'attr'
 * onXxx（on + 大写字母）→ 事件；$xxx → property（去 $）；其余 → attribute。 */
export function classifyProp(name) {
  if (/^on[A-Z]/.test(name)) return 'event';
  if (name.length > 1 && name.startsWith('$')) return 'prop';
  return 'attr';
}

export function eventOf(name) {
  return name.slice(2).toLowerCase();
}

export function propOf(name) {
  return name.slice(1);
}
