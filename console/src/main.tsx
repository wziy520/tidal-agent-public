import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './i18n';
import App from './App';

async function enableMocking(): Promise<void> {
  if (import.meta.env.VITE_DATA_MODE !== 'mock') return;
  const { worker } = await import('./mocks/browser');
  await worker.start({ onUnhandledRequest: 'bypass', quiet: true });
}

const container = document.getElementById('root');
if (!container) throw new Error('缺少 #root 挂载点');

enableMocking()
  .catch(() => undefined)
  .finally(() => {
    createRoot(container).render(
      <StrictMode>
        <App />
      </StrictMode>,
    );
  });