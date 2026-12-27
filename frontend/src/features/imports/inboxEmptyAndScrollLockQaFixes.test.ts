import assert from 'node:assert/strict';
import fs from 'node:fs';
import { describe, it } from 'node:test';
import { createBodyScrollLocker } from '../../ui/bodyScrollLock.ts';

function extractDeclarationsForSelector(css: string, selectorRegex: RegExp): string[] {
  const uncommented = css.replace(/\/\*[\s\S]*?\*\//g, '');
  const bodies: string[] = [];
  const blockRegex = /([^{}]+)\{([^{}]*)\}/g;
  let match: RegExpExecArray | null;
  while ((match = blockRegex.exec(uncommented)) !== null) {
    const selector = match[1]!.trim();
    if (selectorRegex.test(selector)) {
      bodies.push(match[2]!);
    }
  }
  return bodies;
}

function createFakeEnv(options?: {
  bodyOverflow?: string;
  bodyPaddingRight?: string;
  computedBodyPaddingRight?: string;
  rootOverflow?: string;
  innerWidth?: number;
  clientWidth?: number;
  omitRoot?: boolean;
}) {
  const body = {
    style: {
      overflow: options?.bodyOverflow ?? '',
      paddingRight: options?.bodyPaddingRight ?? '',
    },
  };
  const root = options?.omitRoot
    ? null
    : {
        style: {
          overflow: options?.rootOverflow ?? '',
        },
        clientWidth: options?.clientWidth ?? 1440,
      };
  return {
    body,
    root,
    window: {
      innerWidth: options?.innerWidth ?? 1440,
      getComputedStyle: () => ({
        paddingRight: options?.computedBodyPaddingRight ?? options?.bodyPaddingRight ?? '0px',
      }),
    },
  };
}

describe('BUG-oop3wb-R1-9-884f35: body 滚动锁定与 /inbox 筛选空态一键清空', () => {
  it('createBodyScrollLocker 在打开时锁定 body 与 root 滚动，关闭时恢复原始 inline 值', () => {
    const env = createFakeEnv({ bodyOverflow: '', rootOverflow: '' });
    const locker = createBodyScrollLocker(env);

    const release = locker.acquire();
    assert.equal(env.body.style.overflow, 'hidden');
    assert.equal(env.root!.style.overflow, 'hidden');
    assert.equal(locker.getActiveCount(), 1);

    release();
    assert.equal(env.body.style.overflow, '');
    assert.equal(env.root!.style.overflow, '');
    assert.equal(locker.getActiveCount(), 0);
  });

  it('createBodyScrollLocker 保留打开前已有的 overflow 与 paddingRight，并补偿滚动条宽度防抖动', () => {
    const env = createFakeEnv({
      bodyOverflow: 'auto',
      bodyPaddingRight: '',
      computedBodyPaddingRight: '8px',
      rootOverflow: 'clip',
      innerWidth: 1440,
      clientWidth: 1425,
    });
    const locker = createBodyScrollLocker(env);

    const release = locker.acquire();
    assert.equal(env.body.style.overflow, 'hidden');
    assert.equal(env.body.style.paddingRight, '23px');
    assert.equal(env.root!.style.overflow, 'hidden');

    release();
    assert.equal(env.body.style.overflow, 'auto');
    assert.equal(env.body.style.paddingRight, '');
    assert.equal(env.root!.style.overflow, 'clip');
  });

  it('createBodyScrollLocker 在无经典滚动条时不改动 body paddingRight', () => {
    const env = createFakeEnv({
      bodyPaddingRight: '12px',
      computedBodyPaddingRight: '12px',
      innerWidth: 1440,
      clientWidth: 1440,
    });
    const locker = createBodyScrollLocker(env);

    const release = locker.acquire();
    assert.equal(env.body.style.paddingRight, '12px');

    release();
    assert.equal(env.body.style.paddingRight, '12px');
  });

  it('createBodyScrollLocker 支持多层抽屉引用计数与幂等释放', () => {
    const env = createFakeEnv({
      bodyOverflow: 'visible',
      rootOverflow: 'visible',
      innerWidth: 1440,
      clientWidth: 1425,
    });
    const locker = createBodyScrollLocker(env);

    const releaseFirst = locker.acquire();
    const releaseSecond = locker.acquire();
    assert.equal(locker.getActiveCount(), 2);
    assert.equal(env.body.style.overflow, 'hidden');
    assert.equal(env.body.style.paddingRight, '15px');

    // 重复释放第一个锁不得提前解锁或污染引用计数
    releaseFirst();
    releaseFirst();
    assert.equal(locker.getActiveCount(), 1);
    assert.equal(env.body.style.overflow, 'hidden');
    assert.equal(env.body.style.paddingRight, '15px');

    releaseSecond();
    assert.equal(locker.getActiveCount(), 0);
    assert.equal(env.body.style.overflow, 'visible');
    assert.equal(env.body.style.paddingRight, '');
    assert.equal(env.root!.style.overflow, 'visible');
  });

  it('createBodyScrollLocker 在缺少 documentElement 时仍安全锁定和恢复 body', () => {
    const env = createFakeEnv({ omitRoot: true, bodyOverflow: '' });
    const locker = createBodyScrollLocker(env);

    const release = locker.acquire();
    assert.equal(env.body.style.overflow, 'hidden');
    release();
    assert.equal(env.body.style.overflow, '');
  });

  it('SideDrawer 接入 acquireBodyScrollLock 且抽屉遮罩与内容区隔离滚动链', () => {
    const motionTsx = fs.readFileSync(new URL('../../ui/motion.tsx', import.meta.url), 'utf8');
    const workspaceCss = fs.readFileSync(new URL('../../ui/workspace.css', import.meta.url), 'utf8');

    assert.match(motionTsx, /acquireBodyScrollLock/);
    const sideDrawerStart = motionTsx.indexOf('export function SideDrawer(');
    const confirmDialogStart = motionTsx.indexOf('export function ConfirmDialog(');
    assert.ok(sideDrawerStart >= 0 && confirmDialogStart > sideDrawerStart);
    const sideDrawerSlice = motionTsx.slice(sideDrawerStart, confirmDialogStart);
    assert.match(sideDrawerSlice, /return\s+acquireBodyScrollLock\(\)/);

    const backdropCss = extractDeclarationsForSelector(workspaceCss, /^\.ps-drawer-backdrop$/).join('\n');
    const bodyCss = extractDeclarationsForSelector(workspaceCss, /^\.ps-drawer-body$/).join('\n');
    assert.match(backdropCss, /\boverscroll-behavior\s*:\s*contain\s*;/);
    assert.match(bodyCss, /\boverscroll-behavior\s*:\s*contain\s*;/);
  });

  it('/inbox 筛选无结果空态提供一键清空筛选按钮并重置搜索与知识库模式筛选', () => {
    const inboxTsx = fs.readFileSync(new URL('./InboxPage.tsx', import.meta.url), 'utf8');

    assert.match(inboxTsx, /searchInputRef\s*=\s*useRef<HTMLInputElement>\(null\)/);
    assert.match(inboxTsx, /ref=\{searchInputRef\}/);

    const resetFnMatch = inboxTsx.match(/function\s+resetFilters\s*\(\)\s*\{[\s\S]*?\n\s*\}/);
    assert.ok(resetFnMatch, 'expected resetFilters() helper in InboxPage.tsx');
    assert.match(resetFnMatch[0]!, /setQuery\(''\)/);
    assert.match(resetFnMatch[0]!, /setKbFilter\('all'\)/);
    assert.match(resetFnMatch[0]!, /setServerHits\(null\)/);
    assert.match(resetFnMatch[0]!, /setSearchingFullText\(false\)/);
    assert.match(resetFnMatch[0]!, /searchInputRef\.current\?\.focus\(/);

    const emptyMatch = inboxTsx.match(
      /visibleInventory\.length === 0 \? \(\s*<div className="ps-empty"[\s\S]*?<\/div>/,
    );
    assert.ok(emptyMatch, 'expected filtered empty state block in InboxPage.tsx');
    assert.match(emptyMatch[0]!, /data-testid="inbox-empty-filtered"/);
    assert.match(emptyMatch[0]!, /data-testid="inbox-reset-filters-btn"/);
    assert.match(emptyMatch[0]!, /onClick=\{resetFilters\}/);
    assert.match(emptyMatch[0]!, /清空筛选/);
  });
});
