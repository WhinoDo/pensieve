import assert from 'node:assert/strict';
import test from 'node:test';
import {
  bytesToBase64,
  extractFilenameFromDisposition,
} from './desktopDownload.ts';
import {
  IME_POST_COMPOSITION_GRACE_MS,
  isImeKeyEvent,
  isPrimaryModifierKey,
} from './ime.ts';

test('isImeKeyEvent guards isComposing, keyCode 229, composing ref, and macOS post-composition grace window', () => {
  assert.equal(isImeKeyEvent({ isComposing: true }), true);
  assert.equal(isImeKeyEvent({ nativeEvent: { isComposing: true } }), true);
  assert.equal(isImeKeyEvent({ keyCode: 229 }), true);
  assert.equal(isImeKeyEvent({ nativeEvent: { keyCode: 229 } }), true);
  assert.equal(isImeKeyEvent({}, { composing: true }), true);
  assert.equal(
    isImeKeyEvent({}, { composing: false, lastCompositionEndAt: 1000, now: 1000 + IME_POST_COMPOSITION_GRACE_MS - 1 }),
    true,
  );
  assert.equal(
    isImeKeyEvent({}, { composing: false, lastCompositionEndAt: 1000, now: 1000 + IME_POST_COMPOSITION_GRACE_MS }),
    false,
  );
  assert.equal(isImeKeyEvent({ isComposing: false, keyCode: 13 }), false);
});

test('isPrimaryModifierKey isolates macOS Cmd from Ctrl while keeping Ctrl on Windows/Linux', () => {
  assert.equal(isPrimaryModifierKey({ metaKey: true, ctrlKey: false, altKey: false }, 'mac'), true);
  assert.equal(isPrimaryModifierKey({ metaKey: false, ctrlKey: true, altKey: false }, 'mac'), false);
  assert.equal(isPrimaryModifierKey({ metaKey: true, ctrlKey: true, altKey: false }, 'mac'), false);
  assert.equal(isPrimaryModifierKey({ metaKey: true, ctrlKey: false, altKey: true }, 'mac'), false);

  assert.equal(isPrimaryModifierKey({ metaKey: false, ctrlKey: true, altKey: false }, 'windows'), true);
  assert.equal(isPrimaryModifierKey({ metaKey: true, ctrlKey: false, altKey: false }, 'windows'), false);
  assert.equal(isPrimaryModifierKey({ metaKey: false, ctrlKey: true, altKey: false }, 'other'), true);
});

test('bytesToBase64 encodes multi-chunk payloads accurately without stack overflow', () => {
  const bytes = new Uint8Array(70_000);
  for (let i = 0; i < bytes.length; i += 1) {
    bytes[i] = i & 0xff;
  }
  const encoded = bytesToBase64(bytes);
  const decoded = Buffer.from(encoded, 'base64');
  assert.equal(decoded.length, bytes.length);
  assert.equal(decoded[0], 0);
  assert.equal(decoded[255], 255);
  assert.equal(decoded[69_999], 69_999 & 0xff);
  assert.equal(bytesToBase64(new Uint8Array(0)), '');
});

test('extractFilenameFromDisposition parses RFC 5987 UTF-8 and quoted filenames', () => {
  assert.equal(
    extractFilenameFromDisposition(
      "attachment; filename=\"fallback.json\"; filename*=UTF-8''pensieve-%E5%A4%87%E4%BB%BD.json",
      'default.json',
    ),
    'pensieve-备份.json',
  );
  assert.equal(
    extractFilenameFromDisposition('attachment; filename="pensieve-backup-2026.json"', 'default.json'),
    'pensieve-backup-2026.json',
  );
  assert.equal(extractFilenameFromDisposition(null, 'default.json'), 'default.json');
});
