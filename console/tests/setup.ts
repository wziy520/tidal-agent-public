import '@testing-library/jest-dom/vitest';
import { transferableAbortController } from 'node:util';
import { cleanup } from '@testing-library/react';
import { afterAll, afterEach, beforeAll, vi } from 'vitest';
import { resetMockStore } from '../src/mocks/handlers';
import { server } from '../src/mocks/server';
import { tokenStore } from '../src/auth/tokenStore';
import { notify } from '../src/utils/notify';

/**
 * jsdom 的 AbortSignal 与 Node/undici 的 Request 实例不兼容。
 * 统一改用 Node 原生 AbortController/AbortSignal，让 React Router 的 data router
 * 在测试中创建 Request 时不再抛 "Expected signal to be an instance of AbortSignal"。
 */
const nativeAbortController = transferableAbortController();
const NativeAbortSignal = nativeAbortController.signal.constructor as typeof AbortSignal;

class NodeAbortController {
  private readonly inner = transferableAbortController();

  get signal(): AbortSignal {
    return this.inner.signal;
  }

  abort(reason?: unknown): void {
    this.inner.abort(reason);
  }
}

globalThis.AbortController = NodeAbortController as unknown as typeof AbortController;
globalThis.AbortSignal = NativeAbortSignal;

beforeAll(() => {
  server.listen({ onUnhandledRequest: 'error' });
});

afterEach(() => {
  cleanup();
  server.resetHandlers();
  resetMockStore();
  tokenStore.clear();
  window.sessionStorage.clear();
  notify.clear();
  vi.clearAllMocks();
});

afterAll(() => server.close());

class ResizeObserverMock implements ResizeObserver {
  constructor(_callback: ResizeObserverCallback) {}

  observe(): void {}

  unobserve(): void {}

  disconnect(): void {}
}

if (!globalThis.ResizeObserver) {
  globalThis.ResizeObserver = ResizeObserverMock;
}

Object.defineProperty(window, 'matchMedia', {
  writable: true,
  value: (query: string): MediaQueryList => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    dispatchEvent: () => false,
  }),
});

const originalGetComputedStyle = window.getComputedStyle.bind(window);
window.getComputedStyle = (element: Element) => originalGetComputedStyle(element);

Object.defineProperty(window, 'scrollTo', {
  writable: true,
  value: () => undefined,
});

if (!HTMLElement.prototype.scrollIntoView) {
  HTMLElement.prototype.scrollIntoView = () => undefined;
}

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;