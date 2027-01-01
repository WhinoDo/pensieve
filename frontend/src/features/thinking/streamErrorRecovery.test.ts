import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { resolveStreamDoneSyncAction } from './streamDoneGuard.ts';

test('failed completion_reason or prior stream error never marks body as streamed or synced', () => {
  assert.deepEqual(
    resolveStreamDoneSyncAction({ skipped: false, completion_reason: 'failed' }, false),
    { commitStreamed: false, commitSynced: false, isFailed: true },
  );
  assert.deepEqual(
    resolveStreamDoneSyncAction({ skipped: true, completion_reason: 'skipped' }, true),
    { commitStreamed: false, commitSynced: false, isFailed: true },
  );
  assert.deepEqual(
    resolveStreamDoneSyncAction({ skipped: false, completion_reason: 'completed' }, true),
    { commitStreamed: false, commitSynced: false, isFailed: true },
  );
});

test('healthy skipped or completed stream commits expected sync markers', () => {
  assert.deepEqual(
    resolveStreamDoneSyncAction({ skipped: true, completion_reason: 'skipped' }, false),
    { commitStreamed: true, commitSynced: false, isFailed: false },
  );
  assert.deepEqual(
    resolveStreamDoneSyncAction({ skipped: false, completion_reason: 'completed' }, false),
    { commitStreamed: true, commitSynced: true, isFailed: false },
  );
});

test('useThinkingSession wires resolveStreamDoneSyncAction into stream onDone handlers', () => {
  const src = readFileSync(
    resolve(process.cwd(), 'src/features/thinking/useThinkingSession.ts'),
    'utf8',
  );
  assert.match(src, /resolveStreamDoneSyncAction/);
});
