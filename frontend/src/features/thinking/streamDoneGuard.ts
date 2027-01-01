export interface StreamDoneSyncDecision {
  commitStreamed: boolean;
  commitSynced: boolean;
  isFailed: boolean;
}

/**
 * Decides whether a terminal `done` SSE event may advance `lastStreamedBodyRef`
 * and `lastSyncedBodyRef`. Upstream errors (`completion_reason === 'failed'` or
 * any prior `error` SSE event in the same request) must never mark unsynced draft
 * text as synced, allowing clean retry recovery.
 */
export function resolveStreamDoneSyncAction(
  evt: { skipped?: boolean; completion_reason?: string },
  sawStreamError: boolean,
): StreamDoneSyncDecision {
  const isFailed = sawStreamError || evt.completion_reason === 'failed';
  if (isFailed) {
    return {
      commitStreamed: false,
      commitSynced: false,
      isFailed: true,
    };
  }
  return {
    commitStreamed: true,
    commitSynced: !evt.skipped,
    isFailed: false,
  };
}
