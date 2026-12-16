/**
 * 批量读取专用的组件夹具：只挂载既有生产组件 JudgmentPanel，不复制它的逻辑，
 * 也不为测试新增生产路由或全局错误处理器。
 *
 * 用法：把 `?jb_date=YYYY-MM-DD`（可选 `jb_diary`）挂在任意已登录路由上，
 * 测试负责预置本地保存记录与拦截洞察/批量读取接口。
 * 宿主路由用 `?date=` 指向另一个日期，避免真实写作页的面板重复发请求。
 */

import { createRoot } from 'react-dom/client';
import { useEffect, useRef, useState } from 'react';
import { JudgmentPanel } from '../../src/features/writing/JudgmentPanel';
import type { PrepareControl } from './judgment-batch-payloads';

const params = new URLSearchParams(window.location.search);
const initialDate = params.get('jb_date') ?? '';

/** 夹具只提供挂载与数据入口；读取、校验与发布逻辑都在生产组件里。 */
function Harness() {
  const [date, setDate] = useState(initialDate);
  const control = useRef<PrepareControl | null>(null);
  const waiters = useRef(new Map<string, () => void>());
  useEffect(() => {
    const handler = (event: Event) => {
      const detail = (event as CustomEvent<{ date?: string }>).detail;
      if (detail?.date) setDate(detail.date);
    };
    const configure = (event: Event) => { control.current = (event as CustomEvent<PrepareControl>).detail; };
    const release = (event: Event) => { waiters.current.get((event as CustomEvent<string>).detail)?.(); };
    window.addEventListener('judgment-batch:date', handler);
    window.addEventListener('judgment-batch:prepare', configure);
    window.addEventListener('judgment-batch:release-prepare', release);
    host.dataset.harnessReady = 'true';
    return () => {
      window.removeEventListener('judgment-batch:date', handler);
      window.removeEventListener('judgment-batch:prepare', configure);
      window.removeEventListener('judgment-batch:release-prepare', release);
      delete host.dataset.harnessReady;
      for (const resolve of waiters.current.values()) resolve();
    };
  }, []);
  return <JudgmentPanel
    date={date}
    ready={true}
    prepare={async () => {
      const pending = control.current;
      if (pending) {
        host.dataset.prepareStarted = pending.id;
        if (pending.hold) {
          await new Promise<void>(resolve => { waiters.current.set(pending.id, resolve); });
          waiters.current.delete(pending.id);
        }
        if (pending.error) throw new Error(pending.error);
        return pending.input;
      }
      return {
        diary: params.get('jb_diary') ?? 'fixture-diary-0001',
        request: {
          body: params.get('jb_body') ?? '夹具合成正文',
          capture_mode: 'freeform' as const,
          expected_version: 1,
          idempotency_key: 'fixture-idempotency-key',
          accepted_spans: [],
        },
      };
    }} />;
}

const host = document.createElement('div');
host.dataset.testid = 'judgment-batch-harness';
document.getElementById('root')!.style.display = 'none';
document.body.append(host);
const root = createRoot(host);
window.addEventListener('judgment-batch:unmount', () => root.unmount(), { once: true });
root.render(<Harness />);
