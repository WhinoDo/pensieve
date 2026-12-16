import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { DiaryPage } from '../../src/pages/DiaryPage';
import { ToastProvider } from '../../src/ui/toast';

const host = document.createElement('div');
host.dataset.testid = 'legacy-extract-harness';
document.getElementById('root')!.style.display = 'none';
document.body.append(host);
createRoot(host).render(<BrowserRouter><ToastProvider><DiaryPage /></ToastProvider></BrowserRouter>);
