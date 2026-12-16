'use strict';
/* Pensieve 微框架 · 公共出口。
 * 应用只从这里 import：import { h, For, bind, createRouter, mountApp } from './pensieve/index.js';
 * 目录内模块互不越界：signal/reconcile 零 DOM 可 Node 测；html/component/router 才碰浏览器。 */

export {
  createSignal,
  computed,
  effect,
  batch,
  untrack,
  createScope,
  getScope,
  onCleanup,
  flush,
} from './signal.js';

export {
  diffKeys,
  lis,
  movesFor,
  classParts,
  styleParts,
  classifyProp,
  eventOf,
  propOf,
} from './reconcile.js';

export { h, For, Show, bind, bindChecked, bindValue, ref } from './html.js';

export { matchRoute, createRouter } from './router.js';

export { createComponent, mountApp } from './component.js';
