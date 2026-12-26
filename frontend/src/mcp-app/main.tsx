import '../ui/workspace.css';
import './mcp-app.css';
import { Component, StrictMode, type ErrorInfo, type ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import { McpThinkingApp } from './McpThinkingApp';

interface ErrorBoundaryState {
  error: Error | null;
}

class McpErrorBoundary extends Component<{ children: ReactNode }, ErrorBoundaryState> {
  override state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  override componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('[Pensieve MCP App]', error, info.componentStack);
  }

  override render() {
    if (this.state.error) {
      return (
        <div
          style={{
            padding: 20,
            fontSize: 13,
            lineHeight: 1.6,
            color: 'var(--ink, #303432)',
            background: 'var(--paper, #f7f8f6)',
            height: '100%',
            overflow: 'auto',
          }}
        >
          <div style={{ fontWeight: 600, marginBottom: 8 }}>Pensieve 思考画板渲染异常</div>
          <pre
            style={{
              whiteSpace: 'pre-wrap',
              wordBreak: 'break-word',
              fontSize: 12,
              opacity: 0.8,
            }}
          >
            {this.state.error.message}
          </pre>
        </div>
      );
    }
    return this.props.children;
  }
}

const rootEl = document.getElementById('root');
if (rootEl) {
  createRoot(rootEl).render(
    <StrictMode>
      <McpErrorBoundary>
        <McpThinkingApp />
      </McpErrorBoundary>
    </StrictMode>,
  );
}
