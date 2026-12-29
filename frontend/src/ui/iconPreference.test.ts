import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import {
  getIconPreference,
  getResolvedIconTone,
  installDesktopIconSync,
  parseIconPreference,
  resolveIconTone,
  setIconPreference,
  subscribeIconPreference,
  syncIconWithUiTheme,
} from './iconPreference.ts';

describe('iconPreference store', () => {
  it('parses allowed preferences and falls back safely to dark', () => {
    assert.equal(parseIconPreference('dark'), 'dark');
    assert.equal(parseIconPreference('light'), 'light');
    assert.equal(parseIconPreference('auto'), 'auto');
    assert.equal(parseIconPreference('invalid'), 'dark');
    assert.equal(parseIconPreference(null), 'dark');
  });

  it('resolves fixed dark/light tones and follows uiTheme in auto mode', () => {
    assert.equal(resolveIconTone('dark', 'light'), 'dark');
    assert.equal(resolveIconTone('light', 'dark'), 'light');
    assert.equal(resolveIconTone('auto', 'light'), 'light');
    assert.equal(resolveIconTone('auto', 'dark'), 'dark');
  });

  it('notifies subscribers on preference and theme changes in auto mode', () => {
    let calls = 0;
    const unsub = subscribeIconPreference(() => {
      calls += 1;
    });
    try {
      setIconPreference('dark', { syncDesktop: false });
      calls = 0;

      setIconPreference('light', { syncDesktop: false });
      assert.equal(getIconPreference(), 'light');
      assert.equal(getResolvedIconTone(), 'light');
      assert.equal(calls, 1);

      syncIconWithUiTheme('dark');
      assert.equal(getResolvedIconTone(), 'light');
      assert.equal(calls, 1);

      setIconPreference('auto', { syncDesktop: false });
      assert.equal(getIconPreference(), 'auto');
      assert.equal(getResolvedIconTone(), 'dark');
      assert.equal(calls, 2);

      syncIconWithUiTheme('light');
      assert.equal(getResolvedIconTone(), 'light');
      assert.equal(calls, 3);
    } finally {
      unsub();
      setIconPreference('dark', { syncDesktop: false });
    }
  });

  it('hydrates and receives native desktop menu updates without bouncing IPC', async () => {
    let sentToDesktop = 0;
    const holder: {
      handler: ((state: { preference: 'auto' | 'dark' | 'light'; resolved: 'dark' | 'light' }) => void) | null;
    } = { handler: null };
    const mockWindow = {
      addEventListener() {},
      removeEventListener() {},
      pensieveWorkspace: {
        setTheme() {},
        onCommand() {
          return () => {};
        },
        async getIconPreference() {
          return { preference: 'light' as const, resolved: 'light' as const };
        },
        async setIconPreference() {
          sentToDesktop += 1;
          return { preference: 'dark' as const, resolved: 'dark' as const };
        },
        onIconPreference(cb: (state: { preference: 'auto' | 'dark' | 'light'; resolved: 'dark' | 'light' }) => void) {
          holder.handler = cb;
          return () => {
            holder.handler = null;
          };
        },
      },
    };
    const prevWindow = (globalThis as { window?: unknown }).window;
    (globalThis as { window?: unknown }).window = mockWindow;
    try {
      setIconPreference('dark', { syncDesktop: false });
      const dispose = installDesktopIconSync();
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(getIconPreference(), 'light');
      assert.equal(sentToDesktop, 0);

      holder.handler?.({ preference: 'auto', resolved: 'dark' });
      assert.equal(getIconPreference(), 'auto');
      assert.equal(sentToDesktop, 0);

      setIconPreference('dark');
      assert.equal(sentToDesktop, 1);
      dispose();
    } finally {
      if (prevWindow === undefined) {
        delete (globalThis as { window?: unknown }).window;
      } else {
        (globalThis as { window?: unknown }).window = prevWindow;
      }
      setIconPreference('dark', { syncDesktop: false });
    }
  });
});
