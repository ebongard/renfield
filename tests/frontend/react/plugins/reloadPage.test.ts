/**
 * `reloadPage` is the one line that really reloads the document. jsdom does
 * not navigate; it reports the attempt as "not implemented" on its virtual
 * console, which is the observable proof here that a reload was asked for.
 */
import { describe, it, expect } from 'vitest';

import { reloadPage } from '../../../../src/frontend/src/plugins/reloadPage';

interface JsdomVirtualConsole {
  on(event: 'jsdomError', listener: (error: Error) => void): void;
  off(event: 'jsdomError', listener: (error: Error) => void): void;
}

describe('reloadPage', () => {
  it('asks the browser to reload the document', () => {
    const virtualConsole = (window as unknown as { _virtualConsole: JsdomVirtualConsole })._virtualConsole;
    const reported: string[] = [];
    const listener = (error: Error) => reported.push(error.message);
    virtualConsole.on('jsdomError', listener);
    try {
      // Negative control: nothing is reported before the call.
      expect(reported).toEqual([]);
      reloadPage();
      expect(reported).toHaveLength(1);
      expect(reported[0]).toContain('Not implemented: navigation');
    } finally {
      virtualConsole.off('jsdomError', listener);
    }
  });
});
