/**
 * Pensieve「温润木质」零依赖实时交互音效合成引擎（Web Audio API）。
 *
 * 设计约束：
 * - 零外部音频文件、零网络请求，天然符合桌面端 Content-Security-Policy (`default-src 'self'`) 与离线红线；
 * - 惰性初始化 AudioContext，软限幅器防多音削波，空闲零 CPU 占用；
 * - 高频正文输入与 IME `isComposing` 期间绝不发声；窗口隐藏或被动流式事件失焦时自动静默；
 * - 偏好持久化于 `localStorage`（`pensieve-sound-enabled`），支持跨组件/跨标签页同步与一键静音。
 */

export const SOUND_STORAGE_KEY = 'pensieve-sound-enabled';
const SOUND_CHANGE_EVENT = 'pensieve:sound-enabled-change';

export type UiSoundKind =
  | 'pill'
  | 'wheel_open'
  | 'wheel_confirm'
  | 'card_spawn'
  | 'pin_adopt'
  | 'weigh_capture'
  | 'milestone'
  | 'delete'
  | 'undo';

export interface PlayUiSoundOptions {
  /** 被动后台/SSE 流触发（如流式长出卡片）：要求窗口聚焦且 AudioContext 已由前置手势唤醒，避免浏览器自动播放告警。 */
  passive?: boolean;
}

type AudioContextConstructor = typeof AudioContext;

interface WindowWithAudio extends Window {
  AudioContext?: AudioContextConstructor;
  webkitAudioContext?: AudioContextConstructor;
}

interface AudioRig {
  ctx: AudioContext;
  masterGain: GainNode;
  pinkBuffer: AudioBuffer;
}

const DEFAULT_MASTER_VOLUME = 0.62;

/** F 大调五声音阶（温润玫瑰木琴音域，跨两个柔和八度，上限封顶防高频刺耳）。 */
export const WOOD_PENTATONIC_HZ = [
  349.23, // F4
  392.0, // G4
  440.0, // A4
  523.25, // C5
  587.33, // D5
  698.46, // F5
  783.99, // G5
  880.0, // A5
] as const;

const CARD_SPAWN_WALK_HZ = [440.0, 523.25, 587.33, 659.25] as const;

const COOLDOWN_MS: Record<UiSoundKind, number> = {
  pill: 24,
  wheel_open: 45,
  wheel_confirm: 40,
  card_spawn: 72,
  pin_adopt: 45,
  weigh_capture: 60,
  milestone: 90,
  delete: 45,
  undo: 45,
};

let rig: AudioRig | null = null;
let cachedEnabled: boolean | null = null;
const lastPlayedAt = new Map<string, number>();
let spawnArpIndex = 0;
let lastSpawnAt = 0;

function nowMs(): number {
  return typeof performance !== 'undefined' ? performance.now() : Date.now();
}

function readStoredSoundEnabled(): boolean {
  if (typeof window === 'undefined') return true;
  try {
    const raw = window.localStorage.getItem(SOUND_STORAGE_KEY);
    if (raw === 'false') return false;
    if (raw === 'true') return true;
  } catch {
    // 隐私或受限上下文读取失败时保持默认开启。
  }
  return true;
}

export function isSoundEnabled(): boolean {
  if (cachedEnabled === null) {
    cachedEnabled = readStoredSoundEnabled();
  }
  return cachedEnabled;
}

export function setSoundEnabled(enabled: boolean): void {
  cachedEnabled = enabled;
  if (typeof window !== 'undefined') {
    try {
      window.localStorage.setItem(SOUND_STORAGE_KEY, String(enabled));
    } catch {
      // 忽略只读存储异常。
    }
    if (!enabled && rig) {
      try {
        rig.masterGain.gain.setTargetAtTime(0.0001, rig.ctx.currentTime, 0.01);
      } catch {
        // 忽略已关闭上下文。
      }
    } else if (enabled && rig) {
      try {
        rig.masterGain.gain.setTargetAtTime(DEFAULT_MASTER_VOLUME, rig.ctx.currentTime, 0.012);
      } catch {
        // 忽略已关闭上下文。
      }
    }
    window.dispatchEvent(new CustomEvent(SOUND_CHANGE_EVENT));
  }
}

export function toggleSoundEnabled(): boolean {
  const next = !isSoundEnabled();
  setSoundEnabled(next);
  if (next) {
    playUiSound('pill');
  }
  return next;
}

export function subscribeSoundEnabled(onStoreChange: () => void): () => void {
  if (typeof window === 'undefined') return () => {};
  const handleCustom = () => {
    cachedEnabled = readStoredSoundEnabled();
    onStoreChange();
  };
  const handleStorage = (event: StorageEvent) => {
    if (event.key === null || event.key === SOUND_STORAGE_KEY) {
      cachedEnabled = readStoredSoundEnabled();
      onStoreChange();
    }
  };
  window.addEventListener(SOUND_CHANGE_EVENT, handleCustom);
  window.addEventListener('storage', handleStorage);
  return () => {
    window.removeEventListener(SOUND_CHANGE_EVENT, handleCustom);
    window.removeEventListener('storage', handleStorage);
  };
}

/** 计算检查点时间轴划动音高：短链逐级攀升，长链平滑映射至五声音阶避免超高频刺耳。 */
export function computeCheckpointTickFreq(stepIndex: number, totalSteps = 6): number {
  const safeIdx = Math.max(0, Math.floor(stepIndex));
  const scaleLen = WOOD_PENTATONIC_HZ.length;
  if (totalSteps <= scaleLen) {
    return WOOD_PENTATONIC_HZ[Math.min(scaleLen - 1, safeIdx)] ?? 440.0;
  }
  const ratio = Math.min(1, safeIdx / Math.max(1, totalSteps - 1));
  const mappedIdx = Math.min(scaleLen - 1, Math.round(ratio * (scaleLen - 1)));
  return WOOD_PENTATONIC_HZ[mappedIdx] ?? 440.0;
}

/** 计算节点操作轮盘扇区掠过音高：高危删除扇区使用低沉木音预警，常规扇区温和区分。 */
export function computeWheelHoverFreq(sectorIndex: number, isDanger: boolean): number {
  if (isDanger) return 261.63;
  const clamped = Math.max(0, Math.min(7, Math.floor(sectorIndex)));
  return 440.0 + clamped * 36.0;
}

/** 冷却门控（导出纯状态检查供单测验证节流行为）。 */
export function checkSoundCooldown(channelKey: string, cooldownMs: number, timestampMs = nowMs()): boolean {
  const prev = lastPlayedAt.get(channelKey);
  if (prev !== undefined && timestampMs - prev < cooldownMs) {
    return false;
  }
  lastPlayedAt.set(channelKey, timestampMs);
  return true;
}

export function resetSoundEngineStateForTests(): void {
  cachedEnabled = null;
  lastPlayedAt.clear();
  spawnArpIndex = 0;
  lastSpawnAt = 0;
}

function resolveAudioContextCtor(): AudioContextConstructor | null {
  if (typeof window === 'undefined') return null;
  const win = window as WindowWithAudio;
  return win.AudioContext ?? win.webkitAudioContext ?? null;
}

function buildPinkNoiseBuffer(ctx: AudioContext): AudioBuffer {
  const length = Math.max(1, Math.floor(ctx.sampleRate * 0.25));
  const buffer = ctx.createBuffer(1, length, ctx.sampleRate);
  const out = buffer.getChannelData(0);
  let b0 = 0;
  let b1 = 0;
  let b2 = 0;
  let b3 = 0;
  let b4 = 0;
  let b5 = 0;
  let b6 = 0;
  for (let i = 0; i < length; i += 1) {
    const white = Math.random() * 2 - 1;
    b0 = 0.99886 * b0 + white * 0.0555179;
    b1 = 0.99332 * b1 + white * 0.0750759;
    b2 = 0.969 * b2 + white * 0.153852;
    b3 = 0.8665 * b3 + white * 0.3104856;
    b4 = 0.55 * b4 + white * 0.5329522;
    b5 = -0.7616 * b5 - white * 0.016898;
    out[i] = (b0 + b1 + b2 + b3 + b4 + b5 + b6 + white * 0.5362) * 0.11;
    b6 = white * 0.115926;
  }
  return buffer;
}

function ensureAudioRig(allowCreate: boolean): AudioRig | null {
  if (typeof window === 'undefined' || typeof document === 'undefined') return null;
  if (document.visibilityState === 'hidden') return null;
  if (!rig) {
    if (!allowCreate) return null;
    const Ctor = resolveAudioContextCtor();
    if (!Ctor) return null;
    try {
      const ctx = new Ctor();
      const masterGain = ctx.createGain();
      masterGain.gain.value = isSoundEnabled() ? DEFAULT_MASTER_VOLUME : 0.0001;

      const shaper = ctx.createWaveShaper();
      const curve = new Float32Array(1024);
      const norm = Math.tanh(1.35);
      for (let i = 0; i < 1024; i += 1) {
        const x = (i * 2) / 1023 - 1;
        curve[i] = Math.tanh(x * 1.35) / norm;
      }
      shaper.curve = curve;

      masterGain.connect(shaper);
      shaper.connect(ctx.destination);
      rig = {
        ctx,
        masterGain,
        pinkBuffer: buildPinkNoiseBuffer(ctx),
      };
    } catch {
      return null;
    }
  }
  if (rig.ctx.state === 'suspended') {
    if (!allowCreate) return null;
    void rig.ctx.resume().catch(() => {});
  }
  return rig;
}

/**
 * 在首次用户点击或非组合输入按键时静默唤醒 AudioContext（不发声），
 * 确保后续纯键盘写作触发的第一张思考图谱语义卡片也能顺畅播放木琴共鸣音。
 */
export function installSoundGestureUnlock(): () => void {
  if (typeof window === 'undefined') return () => {};
  let active = true;

  const detach = () => {
    if (!active) return;
    active = false;
    window.removeEventListener('pointerdown', onGesture, true);
    window.removeEventListener('keydown', onGesture, true);
  };

  function onGesture(event: Event): void {
    if (event instanceof KeyboardEvent && event.isComposing) return;
    if (!isSoundEnabled()) return;
    const current = ensureAudioRig(true);
    if (current && current.ctx.state === 'running') {
      detach();
    }
  }

  window.addEventListener('pointerdown', onGesture, { capture: true, passive: true });
  window.addEventListener('keydown', onGesture, { capture: true, passive: true });
  return detach;
}

function connectWithPan(rigInstance: AudioRig, source: AudioNode, pan: number): void {
  if (pan !== 0 && typeof rigInstance.ctx.createStereoPanner === 'function') {
    const panner = rigInstance.ctx.createStereoPanner();
    panner.pan.value = Math.max(-1, Math.min(1, pan));
    source.connect(panner);
    panner.connect(rigInstance.masterGain);
    return;
  }
  source.connect(rigInstance.masterGain);
}

function schedulePinkBurst(
  rigInstance: AudioRig,
  params: {
    t: number;
    dur: number;
    freq: number;
    q: number;
    gain: number;
    pan?: number;
  },
): void {
  const { ctx, pinkBuffer } = rigInstance;
  const src = ctx.createBufferSource();
  src.buffer = pinkBuffer;

  const bp = ctx.createBiquadFilter();
  bp.type = 'bandpass';
  bp.frequency.setValueAtTime(params.freq, params.t);
  bp.Q.setValueAtTime(params.q, params.t);

  const env = ctx.createGain();
  env.gain.setValueAtTime(0.0001, params.t);
  env.gain.linearRampToValueAtTime(params.gain, params.t + 0.001);
  env.gain.exponentialRampToValueAtTime(0.0001, params.t + params.dur);

  src.connect(bp);
  bp.connect(env);
  connectWithPan(rigInstance, env, params.pan ?? 0);

  src.start(params.t);
  src.stop(params.t + params.dur + 0.008);
}

function schedulePartial(
  rigInstance: AudioRig,
  params: {
    t: number;
    fStart: number;
    fEnd?: number;
    fSweepDur?: number;
    dur: number;
    attack?: number;
    gain: number;
    type?: OscillatorType;
    lpFreq?: number;
    pan?: number;
  },
): void {
  const { ctx } = rigInstance;
  const osc = ctx.createOscillator();
  osc.type = params.type ?? 'sine';
  osc.frequency.setValueAtTime(params.fStart, params.t);
  if (params.fEnd !== undefined && params.fEnd !== params.fStart) {
    osc.frequency.exponentialRampToValueAtTime(
      Math.max(20, params.fEnd),
      params.t + (params.fSweepDur ?? 0.014),
    );
  }

  const env = ctx.createGain();
  env.gain.setValueAtTime(0.0001, params.t);
  env.gain.linearRampToValueAtTime(params.gain, params.t + (params.attack ?? 0.0018));
  env.gain.exponentialRampToValueAtTime(0.0001, params.t + params.dur);

  if (params.lpFreq) {
    const lp = ctx.createBiquadFilter();
    lp.type = 'lowpass';
    lp.frequency.setValueAtTime(params.lpFreq, params.t);
    lp.Q.value = 0.9;
    osc.connect(lp);
    lp.connect(env);
  } else {
    osc.connect(env);
  }

  connectWithPan(rigInstance, env, params.pan ?? 0);
  osc.start(params.t);
  osc.stop(params.t + params.dur + 0.012);
}

/** 温润玫瑰木模态共鸣：粉红噪声木槌瞬态 + 基频微俯冲 + 2x 暖泛音 + 3.98x 木条快衰模态。 */
function scheduleWoodNote(
  rigInstance: AudioRig,
  t: number,
  freq: number,
  dur = 0.075,
  gain = 0.24,
  pan = 0,
): void {
  schedulePinkBurst(rigInstance, {
    t,
    dur: 0.0055,
    freq: Math.min(1300, freq * 1.9),
    q: 3.2,
    gain: gain * 0.42,
    pan,
  });
  schedulePartial(rigInstance, {
    t,
    fStart: freq * 1.12,
    fEnd: freq,
    fSweepDur: 0.007,
    dur,
    attack: 0.0016,
    gain,
    type: 'sine',
    lpFreq: 1950,
    pan,
  });
  schedulePartial(rigInstance, {
    t,
    fStart: freq * 2.0,
    dur: dur * 0.42,
    attack: 0.0012,
    gain: gain * 0.16,
    type: 'triangle',
    lpFreq: 1850,
    pan,
  });
  schedulePartial(rigInstance, {
    t,
    fStart: freq * 3.98,
    dur: Math.min(0.022, dur * 0.26),
    attack: 0.001,
    gain: gain * 0.13,
    type: 'sine',
    lpFreq: 2400,
    pan,
  });
}

export function playUiSound(kind: UiSoundKind, options?: PlayUiSoundOptions): void {
  if (!isSoundEnabled()) return;
  if (typeof document !== 'undefined') {
    if (document.visibilityState === 'hidden') return;
    if (options?.passive && typeof document.hasFocus === 'function' && !document.hasFocus()) {
      return;
    }
  }
  const stamp = nowMs();
  if (!checkSoundCooldown(kind, COOLDOWN_MS[kind], stamp)) return;

  const activeRig = ensureAudioRig(!options?.passive);
  if (!activeRig) return;
  if (options?.passive && activeRig.ctx.state !== 'running') return;

  try {
    const t = activeRig.ctx.currentTime + 0.002;
    switch (kind) {
      case 'pill':
        scheduleWoodNote(activeRig, t, 392.0, 0.028, 0.22);
        break;
      case 'wheel_open':
        scheduleWoodNote(activeRig, t, 329.63, 0.032, 0.16);
        break;
      case 'wheel_confirm':
        scheduleWoodNote(activeRig, t, 349.23, 0.038, 0.18);
        scheduleWoodNote(activeRig, t + 0.024, 523.25, 0.052, 0.23);
        break;
      case 'card_spawn': {
        if (stamp - lastSpawnAt > 560) {
          spawnArpIndex = 0;
        } else {
          spawnArpIndex = (spawnArpIndex + 1) % CARD_SPAWN_WALK_HZ.length;
        }
        lastSpawnAt = stamp;
        const noteFreq = CARD_SPAWN_WALK_HZ[spawnArpIndex] ?? 440.0;
        scheduleWoodNote(activeRig, t, noteFreq, 0.082, 0.24);
        break;
      }
      case 'pin_adopt':
        scheduleWoodNote(activeRig, t, 392.0, 0.05, 0.19);
        scheduleWoodNote(activeRig, t + 0.032, 587.33, 0.072, 0.24);
        break;
      case 'weigh_capture':
        ([349.23, 440.0, 523.25] as const).forEach((freq, idx) => {
          scheduleWoodNote(activeRig, t + idx * 0.027, freq, 0.065, 0.18 + idx * 0.02);
        });
        break;
      case 'milestone':
        scheduleWoodNote(activeRig, t, 349.23, 0.12, 0.2);
        scheduleWoodNote(activeRig, t + 0.04, 440.0, 0.13, 0.21);
        scheduleWoodNote(activeRig, t + 0.08, 523.25, 0.16, 0.24);
        schedulePartial(activeRig, {
          t: t + 0.08,
          fStart: 698.46,
          dur: 0.12,
          attack: 0.003,
          gain: 0.09,
          type: 'sine',
          lpFreq: 1800,
        });
        break;
      case 'delete':
        schedulePinkBurst(activeRig, {
          t,
          dur: 0.009,
          freq: 480,
          q: 2.4,
          gain: 0.14,
        });
        schedulePartial(activeRig, {
          t,
          fStart: 246.94,
          fEnd: 146.83,
          fSweepDur: 0.06,
          dur: 0.082,
          attack: 0.002,
          gain: 0.26,
          type: 'triangle',
          lpFreq: 680,
        });
        break;
      case 'undo':
        scheduleWoodNote(activeRig, t, 293.66, 0.05, 0.2);
        scheduleWoodNote(activeRig, t + 0.035, 440.0, 0.078, 0.24);
        break;
    }
  } catch {
    // 音频设备异常绝不阻断核心写作与图谱操作。
  }
}

export function playCheckpointTickSound(stepIndex: number, totalSteps = 6): void {
  if (!isSoundEnabled()) return;
  if (!checkSoundCooldown('ckpt_tick', 22)) return;
  const activeRig = ensureAudioRig(true);
  if (!activeRig) return;

  try {
    const freq = computeCheckpointTickFreq(stepIndex, totalSteps);
    const clampedRatio =
      totalSteps > 1 ? Math.max(0, Math.min(1, stepIndex / (totalSteps - 1))) : 0.5;
    const pan = (clampedRatio - 0.5) * 0.34;
    scheduleWoodNote(activeRig, activeRig.ctx.currentTime + 0.001, freq, 0.026, 0.19, pan);
  } catch {
    // 忽略音频调度异常。
  }
}

export function playWheelHoverSound(sectorIndex: number, isDanger = false): void {
  if (!isSoundEnabled()) return;
  if (!checkSoundCooldown('wheel_hover', 22)) return;
  const activeRig = ensureAudioRig(true);
  if (!activeRig) return;

  try {
    const freq = computeWheelHoverFreq(sectorIndex, isDanger);
    const pan = Math.max(-0.22, Math.min(0.22, (sectorIndex - 2) * 0.08));
    scheduleWoodNote(activeRig, activeRig.ctx.currentTime + 0.001, freq, 0.02, 0.16, pan);
  } catch {
    // 忽略音频调度异常。
  }
}

/** 光点触碰思考图谱连线进入滑索穿梭时的清脆上扬双木音。 */
export function playDotRailSnapSound(): void {
  if (!isSoundEnabled()) return;
  if (!checkSoundCooldown('dot_rail_snap', 55)) return;
  const activeRig = ensureAudioRig(true);
  if (!activeRig) return;

  try {
    const t = activeRig.ctx.currentTime + 0.001;
    scheduleWoodNote(activeRig, t, 523.25, 0.032, 0.17);
    scheduleWoodNote(activeRig, t + 0.022, 698.46, 0.046, 0.21);
  } catch {
    // 忽略音频调度异常。
  }
}

/** 光点沿连线穿梭抵达目标语义卡片时的温润落位木琴音。 */
export function playDotArriveCardSound(): void {
  if (!isSoundEnabled()) return;
  if (!checkSoundCooldown('dot_arrive_card', 55)) return;
  const activeRig = ensureAudioRig(true);
  if (!activeRig) return;

  try {
    scheduleWoodNote(activeRig, activeRig.ctx.currentTime + 0.001, 587.33, 0.056, 0.2);
  } catch {
    // 忽略音频调度异常。
  }
}

/** 光点从卡面沉入静默态受方向键唤醒破水浮出时的轻柔水滴上扬泛音（自动沉入保持完全静音不扰读）。 */
export function playDotEmergeSound(): void {
  if (!isSoundEnabled()) return;
  if (!checkSoundCooldown('dot_emerge', 120)) return;
  const activeRig = ensureAudioRig(true);
  if (!activeRig) return;

  try {
    const t = activeRig.ctx.currentTime + 0.001;
    schedulePartial(activeRig, {
      t,
      fStart: 392.0,
      fEnd: 523.25,
      fSweepDur: 0.052,
      dur: 0.095,
      attack: 0.008,
      gain: 0.11,
      type: 'sine',
      lpFreq: 1250,
    });
    schedulePartial(activeRig, {
      t: t + 0.018,
      fStart: 587.33,
      fEnd: 698.46,
      fSweepDur: 0.048,
      dur: 0.075,
      attack: 0.006,
      gain: 0.06,
      type: 'triangle',
      lpFreq: 1450,
    });
  } catch {
    // 忽略音频调度异常。
  }
}
