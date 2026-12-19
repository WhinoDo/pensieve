'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');
const { restoreWindowBounds, normalizeLastDiaryPath } = require('../workspace-state');

const primary = { workArea: { x: 0, y: 24, width: 1920, height: 1056 } };

test('missing or malformed bounds center the default window in the work area', () => {
  for (const saved of [null, undefined, {}, { x: '10', y: 0, width: 1000, height: 700 },
    { x: NaN, y: 0, width: 1000, height: 700 }, { x: 0, y: 0, width: -1, height: 700 },
    { x: Number.MAX_VALUE, y: 0, width: 1000, height: 700 }]) {
    assert.deepEqual(restoreWindowBounds(saved, [primary]), { x: 370, y: 152, width: 1180, height: 800 });
  }
  assert.deepEqual(restoreWindowBounds(null, [null, {}, { workArea: { x: 0, y: 0, width: Infinity, height: 800 } }]),
    { x: 0, y: 0, width: 1180, height: 800 });
});

test('restores the occupied monitor, including negative desktop coordinates', () => {
  const secondary = { workArea: { x: -1920, y: 0, width: 1920, height: 1080 } };
  const saved = { x: -1800, y: 100, width: 1000, height: 700 };
  assert.deepEqual(restoreWindowBounds(saved, [primary, secondary]), saved);
  assert.deepEqual(restoreWindowBounds({ x: 1500, y: 100, width: 1000, height: 700 },
    [primary, { workArea: { x: 1920, y: 0, width: 1920, height: 1080 } }]),
  { x: 1920, y: 100, width: 1000, height: 700 });
});

test('a disconnected monitor centers the saved size on an available monitor', () => {
  assert.deepEqual(restoreWindowBounds({ x: 5000, y: -1000, width: 1000, height: 700 }, [primary]),
    { x: 460, y: 202, width: 1000, height: 700 });
});

test('clamps oversize, off-edge and undersize bounds to the available work area', () => {
  assert.deepEqual(restoreWindowBounds({ x: -100, y: -100, width: 3000, height: 2000 }, [primary]),
    { x: 0, y: 24, width: 1920, height: 1056 });
  assert.deepEqual(restoreWindowBounds({ x: 1900, y: 1000, width: 50, height: 50 }, [primary]),
    { x: 1300, y: 600, width: 620, height: 480 });
  assert.deepEqual(restoreWindowBounds(null, [{ workArea: { x: 10, y: 20, width: 400, height: 300 } }]),
    { x: 10, y: 20, width: 400, height: 300 });
});

test('normalizes valid diary date and thinking board routes and rejects malformed ones', () => {
  for (const date of ['2026-10-21', '2024-02-29', '2000-02-29', '0001-01-01', '9999-12-31']) {
    assert.equal(normalizeLastDiaryPath(`write?date=${date}`), `write?date=${date}`);
    assert.equal(normalizeLastDiaryPath(`/write?date=${date}`), `write?date=${date}`);
  }
  for (const date of ['0000-01-01', '1900-02-29', '2025-02-29', '2026-04-31', '2026-00-01', '2026-13-01', '2026-01-00', '2026-1-01']) {
    assert.equal(normalizeLastDiaryPath(`write?date=${date}`), null);
  }
  for (const boardId of ['board-abcd', 'board-1234567890ab', 'board-alpha_123-XYZ']) {
    assert.equal(normalizeLastDiaryPath(`write?board=${boardId}`), `write?board=${boardId}`);
    assert.equal(normalizeLastDiaryPath(`/write?board=${boardId}`), `write?board=${boardId}`);
  }
  for (const bad of ['write?board=board-123', 'write?board=bad-123456', 'write?board=board-abcd&date=2026-10-21', 'write?board=board-abcd#top', 'https://evil.example/write?board=board-abcd']) {
    assert.equal(normalizeLastDiaryPath(bad), null, bad);
  }
});

test('never restores foreign origins, other routes, fragments or extra query parameters', () => {
  for (const value of [null, {}, 12, '', '/write', 'more?date=2026-10-21', '../write?date=2026-10-21',
    '//example.com/write?date=2026-10-21', 'https://example.com/write?date=2026-10-21',
    'pensieve://app/write?date=2026-10-21', 'write?date=2026-10-21&date=2026-10-22',
    'write?date=2026-10-21#section', 'write?date=2026-10-21\n', ' write?date=2026-10-21',
    'write?date=2026%2D10%2D21', 'write?other=1&date=2026-10-21']) {
    assert.equal(normalizeLastDiaryPath(value), null, String(value));
  }
});
