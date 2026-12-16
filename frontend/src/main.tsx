import './styles.css';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { appBase } from './api/base';
import { App } from './App';
import { ToastProvider } from './ui/toast';

const rootElement = document.getElementById('root');
if (!rootElement) {
  // 缺少挂载点时给出可见的降级提示，而不是抛未捕获异常留下一片空白。
  const fallback = document.createElement('p');
  fallback.className = 'center-note muted';
  fallback.textContent = '页面初始化失败：缺少 #root 挂载点';
  document.body.appendChild(fallback);
} else {
  createRoot(rootElement).render(
    <StrictMode>
      <BrowserRouter basename={appBase || undefined}>
        <ToastProvider>
          <App />
        </ToastProvider>
      </BrowserRouter>
    </StrictMode>,
  );
}
