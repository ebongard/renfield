/**
 * The host API object (issue #1742): what the shell lends to a plugin page.
 *
 * Each library is lent as an explicit list of members. The list is the
 * contract a plugin builds against (`sdk/host-exports.json` feeds the plugin's
 * shims), and it is what keeps the shell's main bundle small: a whole
 * namespace would pin every export of the library there, for every instance.
 */
import { describe, it, expect } from 'vitest';
import * as React from 'react';
import * as ReactRouter from 'react-router';
import * as ReactQuery from '@tanstack/react-query';
import * as ReactI18next from 'react-i18next';

import { hostApi, installHostApi } from '../../../../src/frontend/src/plugins/hostApi';
import { HOST_API_VERSION } from '../../../../src/frontend/src/plugins/types';
import hostExports from '../../../../src/frontend/src/plugins/sdk/host-exports.json';

/** Import specifier of a plugin -> the member of the host API behind it. */
const LIBRARIES = {
  react: hostApi.React,
  'react-dom': hostApi.ReactDOM,
  'react/jsx-runtime': hostApi.jsxRuntime,
  'react-router': hostApi.router,
  '@tanstack/react-query': hostApi.reactQuery,
  'react-i18next': hostApi.reactI18next,
} as const;

describe('hostApi', () => {
  it('states the host API version', () => {
    expect(hostApi.apiVersion).toBe(HOST_API_VERSION);
  });

  it('lists the same libraries as the export list plugins are built from', () => {
    expect(Object.keys(hostExports).sort()).toEqual(Object.keys(LIBRARIES).sort());
  });

  it.each(Object.entries(LIBRARIES))('lends exactly the listed members of %s', (specifier, library) => {
    const listed = hostExports[specifier as keyof typeof hostExports];
    expect(Object.keys(library).sort()).toEqual([...listed].sort());
    // Every listed member exists: a shim would otherwise export `undefined`.
    for (const name of listed) {
      expect(library[name as keyof typeof library], `${specifier}.${name}`).toBeDefined();
    }
  });

  it.each([
    ['react', hostApi.React, React],
    ['react-router', hostApi.router, ReactRouter],
    ['@tanstack/react-query', hostApi.reactQuery, ReactQuery],
    ['react-i18next', hostApi.reactI18next, ReactI18next],
  ] as const)('lends a selection of %s, not the whole namespace', (_specifier, lent, namespace) => {
    const all = Object.keys(namespace).filter((name) => name !== 'default');
    expect(Object.keys(lent).length).toBeLessThan(all.length);
    // The members that are lent are the shell's own instances, not copies.
    for (const [name, member] of Object.entries(lent)) {
      expect(member, name).toBe(namespace[name as keyof typeof namespace]);
    }
  });

  it('is frozen, down to each library', () => {
    expect(Object.isFrozen(hostApi)).toBe(true);
    for (const library of Object.values(LIBRARIES)) {
      expect(Object.isFrozen(library)).toBe(true);
    }
  });

  it('is published under a global that can be neither replaced nor removed', () => {
    expect(installHostApi()).toBe(hostApi);
    expect(globalThis.__RENFIELD_PLUGIN_HOST__).toBe(hostApi);
    expect(() => {
      globalThis.__RENFIELD_PLUGIN_HOST__ = undefined;
    }).toThrow(TypeError);
    expect(Reflect.deleteProperty(globalThis, '__RENFIELD_PLUGIN_HOST__')).toBe(false);
    // Publishing again is harmless.
    expect(installHostApi()).toBe(hostApi);
    expect(globalThis.__RENFIELD_PLUGIN_HOST__).toBe(hostApi);
  });
});
