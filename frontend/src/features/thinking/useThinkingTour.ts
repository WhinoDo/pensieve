import { useCallback, useEffect, useRef, useState } from 'react';
import { streamThinkingTour } from './api';
import type {
  EngineTier,
  ThinkingGraphState,
  TourMetaPayload,
  TourStepState,
} from './types';

export type TourStatus = 'idle' | 'loading' | 'playing' | 'paused' | 'completed' | 'error';

export interface TourFocusRequest {
  nodeIds: string[];
  primaryNodeId: string;
  isOverview: boolean;
  stepIndex: number;
  nonce: number;
}

export interface UseThinkingTourParams {
  diaryId: string;
  body: string;
  graph: ThinkingGraphState;
  windowActive: boolean;
  onEnsureNodesVisible?: (nodeIds: string[]) => void;
}

const MIN_STEP_READ_MS = 3800;
const MAX_STEP_READ_MS = 8600;
const MS_PER_CHAR = 68;

export function computeTourStepDurationMs(narration: string): number {
  const len = Array.from(narration.trim()).length;
  return Math.max(MIN_STEP_READ_MS, Math.min(MAX_STEP_READ_MS, len * MS_PER_CHAR));
}

export function useThinkingTour({
  diaryId,
  body,
  graph,
  windowActive,
  onEnsureNodesVisible,
}: UseThinkingTourParams) {
  const [status, setStatus] = useState<TourStatus>('idle');
  const [steps, setSteps] = useState<TourStepState[]>([]);
  const [activeStepIndex, setActiveStepIndex] = useState(0);
  const [streamDone, setStreamDone] = useState(false);
  const [meta, setMeta] = useState<TourMetaPayload | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [pausedByUserPan, setPausedByUserPan] = useState(false);
  const [tokPerSec, setTokPerSec] = useState<number | null>(null);
  const [focusRequest, setFocusRequest] = useState<TourFocusRequest | null>(null);
  const [fallbackUsed, setFallbackUsed] = useState(false);

  const abortRef = useRef<AbortController | null>(null);
  const seqRef = useRef(0);
  const stepsRef = useRef<TourStepState[]>([]);
  stepsRef.current = steps;
  const activeStepRef = useRef(0);
  activeStepRef.current = activeStepIndex;
  const statusRef = useRef<TourStatus>('idle');
  statusRef.current = status;
  const streamDoneRef = useRef(false);
  streamDoneRef.current = streamDone;
  const diaryIdRef = useRef(diaryId);
  const onEnsureVisibleRef = useRef(onEnsureNodesVisible);
  onEnsureVisibleRef.current = onEnsureNodesVisible;

  const emitFocusForStep = useCallback((step: TourStepState | undefined) => {
    if (!step) return;
    if (step.kind === 'milestone' && step.focusNodeIds.length > 0) {
      onEnsureVisibleRef.current?.(step.focusNodeIds);
    }
    setFocusRequest((prev) => ({
      nodeIds: step.focusNodeIds,
      primaryNodeId: step.primaryNodeId,
      isOverview: step.kind === 'overview',
      stepIndex: step.stepIndex,
      nonce: (prev?.nonce ?? 0) + 1,
    }));
  }, []);

  const stopTour = useCallback(() => {
    seqRef.current += 1;
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
    setStatus('idle');
    setSteps([]);
    setActiveStepIndex(0);
    setStreamDone(false);
    setMeta(null);
    setErrorMessage(null);
    setPausedByUserPan(false);
    setTokPerSec(null);
    setFocusRequest(null);
    setFallbackUsed(false);
  }, []);

  // 切换日记或思考画板时自动结束旧导读，避免跨画板残留镜头与讲解
  useEffect(() => {
    if (diaryIdRef.current !== diaryId) {
      diaryIdRef.current = diaryId;
      stopTour();
    }
  }, [diaryId, stopTour]);

  useEffect(() => {
    return () => {
      if (abortRef.current) {
        abortRef.current.abort();
        abortRef.current = null;
      }
    };
  }, []);

  const startTour = useCallback(
    (options?: { rootNodeId?: string | null; engineTier?: EngineTier }) => {
      const solidNodes = graph.nodes.filter((n) => n.kind !== 'ghost_question');
      if (solidNodes.length === 0) return;

      if (abortRef.current) {
        abortRef.current.abort();
        abortRef.current = null;
      }
      const nextSeq = seqRef.current + 1;
      seqRef.current = nextSeq;
      const controller = new AbortController();
      abortRef.current = controller;

      setStatus('loading');
      setSteps([]);
      stepsRef.current = [];
      setActiveStepIndex(0);
      activeStepRef.current = 0;
      setStreamDone(false);
      streamDoneRef.current = false;
      setMeta(null);
      setErrorMessage(null);
      setPausedByUserPan(false);
      setTokPerSec(null);
      setFallbackUsed(false);

      // 起手先平滑拉远适配全局，让用户在首帧流式文字到达前立刻获得全景视角
      const initialIds = solidNodes.map((n) => n.id);
      setFocusRequest((prev) => ({
        nodeIds: initialIds,
        primaryNodeId: initialIds[0] ?? '',
        isOverview: true,
        stepIndex: 0,
        nonce: (prev?.nonce ?? 0) + 1,
      }));

      void streamThinkingTour(
        {
          diary_id: diaryId,
          body,
          graph: {
            nodes: graph.nodes.map((n) => ({
              id: n.id,
              kind: n.kind,
              label: n.label,
              parent_id: n.parent_id,
              evidence: n.evidence,
              insert_skeleton: n.insert_skeleton,
              pinned: n.pinned,
              x: n.x,
              y: n.y,
              origin: n.origin,
              stage: n.stage,
              collapsed: n.collapsed,
              note: n.note,
              ai_review: n.ai_review,
              latex: n.latex,
              ref_doc_ids: n.ref_doc_ids,
              personal_eligible: n.personal_eligible,
            })),
            edges: graph.edges.map((e) => ({
              id: e.id,
              from: e.from,
              to: e.to,
              relation: e.relation,
              edge_kind: e.edge_kind,
            })),
          },
          root_node_id: options?.rootNodeId ?? null,
          engine_tier: options?.engineTier ?? 'local',
          seq: nextSeq,
        },
        {
          onMeta: (payload) => {
            if (seqRef.current !== nextSeq) return;
            setMeta(payload);
            if (payload.fallback) setFallbackUsed(true);
          },
          onStep: (payload) => {
            if (seqRef.current !== nextSeq) return;
            const newStep: TourStepState = {
              stepIndex: payload.step_index,
              kind: payload.kind,
              title: payload.title,
              primaryNodeId: payload.primary_node_id,
              focusNodeIds: payload.focus_node_ids,
              narration: '',
              fallback: payload.fallback,
            };
            if (payload.fallback) setFallbackUsed(true);
            setSteps((prev) => {
              const existingIdx = prev.findIndex((s) => s.stepIndex === newStep.stepIndex);
              if (existingIdx >= 0) {
                const next = [...prev];
                next[existingIdx] = newStep;
                stepsRef.current = next;
                return next;
              }
              const next = [...prev, newStep].sort((a, b) => a.stepIndex - b.stepIndex);
              stepsRef.current = next;
              return next;
            });
            if (newStep.stepIndex === 0) {
              setStatus('playing');
              setActiveStepIndex(0);
              activeStepRef.current = 0;
              emitFocusForStep(newStep);
            }
          },
          onDelta: (payload) => {
            if (seqRef.current !== nextSeq) return;
            if (payload.tok_per_sec > 0) setTokPerSec(payload.tok_per_sec);
            setSteps((prev) => {
              const idx = prev.findIndex((s) => s.stepIndex === payload.step_index);
              if (idx < 0) return prev;
              const target = prev[idx]!;
              const next = [...prev];
              next[idx] = {
                ...target,
                narration: target.narration + payload.delta,
              };
              stepsRef.current = next;
              return next;
            });
          },
          onError: (payload) => {
            if (seqRef.current !== nextSeq) return;
            setErrorMessage(payload.message);
          },
          onDone: (payload) => {
            if (seqRef.current !== nextSeq) return;
            setStreamDone(true);
            streamDoneRef.current = true;
            if (payload.fallback) setFallbackUsed(true);
            if (payload.tok_per_sec > 0) setTokPerSec(payload.tok_per_sec);
            if (stepsRef.current.length === 0) {
              setStatus('error');
              setErrorMessage((prev) => prev ?? '未能生成导读步骤，请稍后重试。');
            }
          },
        },
        controller.signal,
      ).catch((err: unknown) => {
        if (controller.signal.aborted || seqRef.current !== nextSeq) return;
        setStreamDone(true);
        streamDoneRef.current = true;
        setStatus('error');
        setErrorMessage(err instanceof Error ? err.message : 'AI 导读请求失败');
      }).finally(() => {
        if (abortRef.current === controller) {
          abortRef.current = null;
        }
      });
    },
    [diaryId, body, graph.nodes, graph.edges, emitFocusForStep],
  );

  const goToStep = useCallback(
    (targetIdx: number, options?: { keepPaused?: boolean }) => {
      const list = stepsRef.current;
      if (list.length === 0) return;
      const clamped = Math.max(0, Math.min(list.length - 1, targetIdx));
      const step = list[clamped];
      if (!step) return;
      setActiveStepIndex(clamped);
      activeStepRef.current = clamped;
      emitFocusForStep(step);
      if (!options?.keepPaused && statusRef.current === 'completed' && clamped < list.length - 1) {
        setStatus('paused');
      }
    },
    [emitFocusForStep],
  );

  const nextStep = useCallback(() => {
    const list = stepsRef.current;
    if (list.length === 0) return;
    if (activeStepRef.current + 1 < list.length) {
      goToStep(activeStepRef.current + 1, { keepPaused: true });
    } else if (streamDoneRef.current) {
      setStatus('completed');
    }
  }, [goToStep]);

  const prevStep = useCallback(() => {
    if (activeStepRef.current > 0) {
      goToStep(activeStepRef.current - 1, { keepPaused: true });
    }
  }, [goToStep]);

  const togglePlayPause = useCallback(() => {
    const cur = statusRef.current;
    if (cur === 'playing') {
      setStatus('paused');
      setPausedByUserPan(false);
    } else if (cur === 'paused') {
      setStatus('playing');
      setPausedByUserPan(false);
      const step = stepsRef.current[activeStepRef.current];
      if (step) emitFocusForStep(step);
    } else if (cur === 'completed') {
      setStatus('playing');
      setPausedByUserPan(false);
      goToStep(0, { keepPaused: true });
    }
  }, [emitFocusForStep, goToStep]);

  const pauseForUserPan = useCallback(() => {
    if (statusRef.current === 'playing') {
      setStatus('paused');
      setPausedByUserPan(true);
    }
  }, []);

  // 按阅读节奏自动推进镜头（仅在 playing 且窗口前台活跃时计时；后台已预缓冲下一站）
  const activeStep = steps[activeStepIndex] ?? null;
  const activeNarration = activeStep?.narration ?? '';
  const hasNextLoadedStep = activeStepIndex + 1 < steps.length;
  const isActiveStepComplete = hasNextLoadedStep || streamDone;

  useEffect(() => {
    if (status !== 'playing' || !windowActive || !activeStep) return;
    if (!isActiveStepComplete) return;
    const waitMs = computeTourStepDurationMs(activeNarration);
    const timer = window.setTimeout(() => {
      if (statusRef.current !== 'playing') return;
      const list = stepsRef.current;
      if (activeStepRef.current + 1 < list.length) {
        const nextIdx = activeStepRef.current + 1;
        setActiveStepIndex(nextIdx);
        activeStepRef.current = nextIdx;
        emitFocusForStep(list[nextIdx]);
      } else if (streamDoneRef.current) {
        setStatus('completed');
      }
    }, waitMs);
    return () => window.clearTimeout(timer);
  }, [
    status,
    windowActive,
    activeStep,
    activeStepIndex,
    activeNarration,
    isActiveStepComplete,
    emitFocusForStep,
  ]);

  const isTourOpen = status !== 'idle';
  const highlightedNodeIds =
    isTourOpen && activeStep && activeStep.kind === 'milestone'
      ? activeStep.focusNodeIds
      : [];

  return {
    status,
    isTourOpen,
    steps,
    activeStepIndex,
    activeStep,
    streamDone,
    meta,
    errorMessage,
    pausedByUserPan,
    tokPerSec,
    fallbackUsed,
    focusRequest,
    highlightedNodeIds,
    startTour,
    stopTour,
    goToStep,
    nextStep,
    prevStep,
    togglePlayPause,
    pauseForUserPan,
  };
}
