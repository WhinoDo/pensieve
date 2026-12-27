import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { countDisplayWords } from './wordCount.ts';

test('BUG-299cb0-R4-9: countDisplayWords counts ZWJ and VS16 emoji sequences as single graphemes', () => {
  assert.equal(countDisplayWords(''), 0);
  assert.equal(countDisplayWords('   \n\t\r\n\u3000 '), 0);
  assert.equal(countDisplayWords('\u200D\uFE0F\uFE0E\u200B'), 0);

  // Complex ZWJ family/profession/flag sequences count as 1 user-perceived character each
  assert.equal(countDisplayWords('👨‍👩‍👧‍👦'), 1);
  assert.equal(countDisplayWords('🚀👨‍💻🛠️✨👨‍👩‍👧‍👦'), 5);
  assert.equal(countDisplayWords('🏳️‍🌈👩‍🚀🧑‍🔬'), 3);

  // Skin-tone modifier, regional indicator flag, combining mark
  assert.equal(countDisplayWords('👍🏽'), 1);
  assert.equal(countDisplayWords('🇨🇳'), 1);
  assert.equal(countDisplayWords('cafe\u0301'), 4);

  // Mixed CJK, ASCII, punctuation, whitespace, and ZWJ emojis
  const sample = '思考 🚀👨‍💻🛠️✨👨‍👩‍👧‍👦\n🏳️‍🌈👩‍🚀🧑‍🔬 abc 123！';
  assert.equal(countDisplayWords(sample), 2 + 5 + 3 + 3 + 4);

  // WritePage must use countDisplayWords on displayedText instead of raw code-point length
  const writePageTsx = readFileSync(new URL('./WritePage.tsx', import.meta.url), 'utf8');
  assert.match(writePageTsx, /countDisplayWords\(displayedText\)/);
  assert.ok(!writePageTsx.includes("Array.from(text.replace(/\\s/g, '')).length"));
});
