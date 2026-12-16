import './writing-scene.css';
import { JudgmentReview } from '../dataset/JudgmentReview';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { components } from '../../api/schema';
import type { Judgment } from './api';

type Evidence = components['schemas']['Evidence'];
type Field = { id: string; label: string; text: string; refs: Evidence[] };
const phases = ['保留原文', '标记证据', '抽离片段', '形成草稿'];

/** Animate only evidence validated against the frozen submission, using code-point offsets. */
export function JudgmentAnimation({ raw, revision, cases, autoPlay, onChange }: {
  raw: string; revision: string; cases: Judgment[]; autoPlay: boolean; onChange: (item: Judgment) => void;
}) {
  const [selected, setSelected] = useState(0);
  const [replay, setReplay] = useState(0);
  // 用 window.matchMedia 并判空：SSR/jsdom 环境下没有全局 matchMedia
  const [reduced, setReduced] = useState(() => typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  const [phase, setPhase] = useState(autoPlay && !reduced ? 0 : 3);
  const [focus, setFocus] = useState<string | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const snapshots = useRef<DOMRect[]>([]);
  const animations = useRef<Animation[]>([]);
  const timers = useRef<ReturnType<typeof setTimeout>[]>([]);
  const item = cases[Math.min(selected, cases.length - 1)]; // Parent mounts only for nonempty results.
  const chars = useMemo(() => Array.from(raw), [raw]);
  const fields = useMemo<Field[]>(() => {
    if (!item) return [];
    const entries = item.options.map((o, i) => ({ key: `options.${o.option_id}`, label: `选项 ${i + 1}`, text: o.text }));
    if (item.observed_option_id) entries.push({ key: 'observed_option_id', label: '实际行为', text: '' });
    return entries.flatMap((entry, i) => {
      const refs = (item.field_evidence[entry.key] ?? []).filter((e): e is Evidence => 'revision_id' in e);
      if (!refs.length || refs.some(e => e.revision_id !== revision || e.start < 0 || e.end > chars.length || e.end <= e.start || chars.slice(e.start, e.end).join('') !== e.quote)) return [];
      return [{ id: `field-${i}`, label: entry.label, text: entry.text || refs.map(e => e.quote).join(''), refs }];
    });
  }, [item, chars, revision]);
  const windows = useMemo(() => {
    const ranges = fields.flatMap(f => f.refs.map(e => [Math.max(0, e.start - 48), Math.min(chars.length, e.end + 48)] as [number, number])).sort((a, b) => a[0] - b[0]);
    const merged: [number, number][] = [];
    for (const range of ranges) {
      const last = merged[merged.length - 1];
      if (last && range[0] <= last[1]) last[1] = Math.max(last[1], range[1]);
      else merged.push([...range]);
    }
    return merged;
  }, [fields, chars]);
  function stop() {
    timers.current.forEach(clearTimeout); timers.current = [];
    animations.current.forEach(a => a.cancel()); animations.current = [];
  }
  function advance(next: number) {
    snapshots.current = Array.from(root.current?.querySelectorAll<HTMLElement>('[data-token]') ?? []).map(node => node.getBoundingClientRect());
    setFocus(null); setPhase(next);
  }
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const media = window.matchMedia('(prefers-reduced-motion: reduce)');
    const update = () => setReduced(media.matches);
    media.addEventListener('change', update);
    return () => media.removeEventListener('change', update);
  }, []);
  useEffect(() => {
    stop(); setFocus(null);
    if (reduced || (!autoPlay && replay === 0) || !fields.length) { setPhase(3); return; }
    setPhase(0); setFocus(null);
    timers.current = [800, 2200, 4000].map((delay, index) => setTimeout(() => advance(index + 1), delay));
    return stop;
    // 依赖 fields.length 而非 fields：父组件每次回填答案都会重建 item 对象，
    // 数组身份变化不应重启动画；stop/advance 只操作 ref 与 setState，保持稳定不列入。
  }, [item?.case_id, autoPlay, replay, reduced, fields.length]);
  useEffect(() => {
    // cases 变化后把 selected 收敛回有效范围，避免导航/文案越界
    if (selected > cases.length - 1) setSelected(Math.max(0, cases.length - 1));
  }, [cases.length, selected]);
  useLayoutEffect(() => {
    if (reduced || phase < 2) return;
    const host = root.current;
    const nodes = host?.querySelectorAll<HTMLElement>('[data-token]');
    nodes?.forEach((node, i) => {
      const source = phase === 2 ? host?.querySelector<HTMLElement>(`[data-evidence~="${fields[i]?.id}"]`)?.getBoundingClientRect() : snapshots.current[i];
      if (!source || !source.width) return;
      const target = node.getBoundingClientRect();
      animations.current.push(node.animate([
        { transform: `translate(${source.left - target.left}px, ${source.top - target.top}px)` },
        { transform: 'translate(0, 0)' },
      ], { duration: 700, delay: Math.min(i, 5) * 70, easing: 'cubic-bezier(.2,.75,.2,1)', fill: 'backwards' }));
    });
    return () => { animations.current.forEach(a => a.cancel()); animations.current = []; };
  }, [phase, reduced, fields]);
  function locate(id: string) {
    setFocus(id);
    root.current?.querySelector<HTMLElement>(`[data-evidence~="${id}"]`)?.scrollIntoView({ behavior: reduced ? 'instant' : 'smooth', block: 'nearest' });
  }
  // 空结果（父组件轮询出错时可能 setCases([])）直接不渲染；此判断必须在全部 Hook 之后。
  if (!item) return null;
  return <div className="judgment-motion" ref={root} data-phase={phase} role="region" aria-label="整理过程">
    <div className="judgment-motion-controls">
      <p role="status">{phase < 3 ? `${phases[phase]} · ${selected + 1}/${cases.length}` : '整理完成 · 核对与用途'}</p>
      {phase < 3 ? <button onClick={() => { stop(); snapshots.current = []; setPhase(3); }}>跳过动画</button>
        : !reduced && <button onClick={() => setReplay(v => v + 1)}>重播整理过程</button>}
    </div>
    <ol className="judgment-phases" aria-label="整理分镜">{phases.map((label, i) => <li key={label} aria-current={phase === i ? 'step' : undefined} data-complete={i <= phase}>{label}</li>)}</ol>
    {cases.length > 1 && <nav className="judgment-motion-controls" aria-label="选择事件">
      <button disabled={selected === 0} onClick={() => { setSelected(v => v - 1); setReplay(v => v + 1); }}>上一个事件</button>
      <span>事件 {selected + 1} / {cases.length}</span>
      <button disabled={selected === cases.length - 1} onClick={() => { setSelected(v => v + 1); setReplay(v => v + 1); }}>下一个事件</button>
    </nav>}
    <div className="judgment-motion-layout">
      <div className="judgment-source"><h3>提交原文 · 只读</h3>
        {windows.map(([start, end]) => {
          const cuts = [...new Set([start, end, ...fields.flatMap(f => f.refs.flatMap(e => [Math.max(start, Math.min(end, e.start)), Math.max(start, Math.min(end, e.end))]))])].sort((a, b) => a - b);
          return <p key={start} className="judgment-excerpt">{start > 0 && <span>…</span>}{cuts.slice(0, -1).map((a, i) => {
            const b = cuts[i + 1]!, ids = fields.filter(f => f.refs.some(e => e.start < b && e.end > a)).map(f => f.id);
            const text = chars.slice(a, b).join('');
            return ids.length ? <mark key={a} data-evidence={ids.join(' ')} data-focused={focus !== null && ids.includes(focus)}>{text}</mark> : <span key={a}>{text}</span>;
          })}{end < chars.length && <span>…</span>}</p>;
        })}
        {!fields.length && <p>证据范围与提交原文不一致，已跳过动画，请核对来源。</p>}
        {(windows.length !== 1 || windows[0]?.[0] !== 0 || windows[0]?.[1] !== chars.length) && <details><summary>查看完整提交原文</summary><p className="judgment-excerpt">{raw}</p></details>}
      </div>
      <article className="judgment-case judgment-assembly" hidden={phase < 2}>
        <h3>{phase === 2 ? '原文中的证据片段' : '待核对的选择'}</h3>
        <div className="judgment-pieces">{fields.map(field => <div className="judgment-piece" key={field.id}>
          <span className="judgment-field-label">{field.label}</span>
          <button className="judgment-token" data-token={field.id} onClick={() => locate(field.id)} aria-label={`${field.label}：${field.text}，查看原文出处`}>{field.text}</button>
        </div>)}</div>
        {phase === 3 && <>
          <JudgmentReview key={item.case_version} item={item} onChange={onChange} />
        </>}
      </article>
    </div>
  </div>;
}
