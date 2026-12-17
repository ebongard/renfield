/**
 * The host API global across a second evaluation of `hostApi.ts` (issue
 * #1742). In development a hot reload evaluates the module again; the global
 * the first evaluation published can be neither replaced nor removed, so the
 * second one must not try -- or every plugin load fails with "Cannot redefine
 * property" until a full page reload.
 *
 * Own file: the global outlives the module registry, and these tests need it
 * unpublished at the start.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';

type HostApiModule = typeof import('../../../../src/frontend/src/plugins/hostApi');

async function evaluate(): Promise<HostApiModule> {
  vi.resetModules();
  return import('../../../../src/frontend/src/plugins/hostApi');
}

describe('installHostApi across a second evaluation of the module', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('keeps working after a development hot reload, with the global still locked', async () => {
    expect(globalThis.__RENFIELD_PLUGIN_HOST__).toBeUndefined();
    const first = await evaluate();
    expect(first.installHostApi()).toBe(first.hostApi);

    const second = await evaluate();
    expect(() => second.installHostApi()).not.toThrow();
    // The reloaded module adopts the published object: plugins and shell agree.
    expect(second.installHostApi()).toBe(first.hostApi);
    expect(second.hostApi).toBe(first.hostApi);

    const descriptor = Object.getOwnPropertyDescriptor(globalThis, '__RENFIELD_PLUGIN_HOST__');
    expect(descriptor).toMatchObject({ value: first.hostApi, writable: false, configurable: false });
  });

  it('adopts nothing in a production build: an occupied global is never taken over', async () => {
    // Runs after the test above, so the global is occupied -- for this module
    // evaluation it is an object someone else published.
    const occupant = globalThis.__RENFIELD_PLUGIN_HOST__;
    expect(occupant).toBeDefined();
    vi.stubEnv('DEV', false);

    const production = await evaluate();
    expect(production.hostApi).not.toBe(occupant);
    expect(() => production.installHostApi()).toThrow(TypeError);
    expect(globalThis.__RENFIELD_PLUGIN_HOST__).toBe(occupant);
  });
});
