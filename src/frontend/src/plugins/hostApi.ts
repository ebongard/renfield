/**
 * The host API: everything the shell lends to a plugin page.
 *
 * A plugin bundle contains none of these libraries. Its build redirects
 * `react`, `react/jsx-runtime`, `react-dom`, `react-router`,
 * `@tanstack/react-query` and `react-i18next` to this object, so the plugin's
 * hooks run on the shell's React, read the shell's router and query-client
 * contexts and translate through the shell's i18n instance. A second copy of
 * any of them would break hooks and contexts.
 *
 * The object is frozen and versioned (`HOST_API_VERSION`): it is a public
 * contract. Adding a member is compatible; removing or changing one is a new
 * version.
 *
 * Each library is lent as an EXPLICIT list of members, never as a whole
 * namespace. The list is the contract, and it is what keeps the shell's bundle
 * small: these libraries live in the main chunk, and a namespace import would
 * keep every export of them there that tree shaking otherwise drops -- for
 * every instance, with or without plugins. The names are mirrored in
 * `sdk/host-exports.json`, from which a plugin's build generates its shims; a
 * test holds the two together.
 *
 * What an instance without plugin pages still pays: the members listed here
 * that the shell does not use itself stay in the main chunk. This module
 * itself is only reachable from the lazily loaded `PluginPage` chunk, which
 * such an instance never requests (it is kept out of the service worker's
 * precache, see vite.config.ts).
 */
import {
  Activity,
  Children,
  Component,
  Fragment,
  Profiler,
  PureComponent,
  StrictMode,
  Suspense,
  cloneElement,
  createContext,
  createElement,
  createRef,
  forwardRef,
  isValidElement,
  lazy,
  memo,
  startTransition,
  use,
  useActionState,
  useCallback,
  useContext,
  useDebugValue,
  useDeferredValue,
  useEffect,
  useEffectEvent,
  useId,
  useImperativeHandle,
  useInsertionEffect,
  useLayoutEffect,
  useMemo,
  useOptimistic,
  useReducer,
  useRef,
  useState,
  useSyncExternalStore,
  useTransition,
  version as reactVersion,
} from 'react';
import { createPortal, flushSync, useFormStatus, version as reactDomVersion } from 'react-dom';
import { Fragment as JsxFragment, jsx, jsxs } from 'react/jsx-runtime';
import {
  Link,
  NavLink,
  Navigate,
  Outlet,
  Route,
  Routes,
  createSearchParams,
  generatePath,
  matchPath,
  resolvePath,
  useHref,
  useLocation,
  useMatch,
  useNavigate,
  useOutletContext,
  useParams,
  useResolvedPath,
  useSearchParams,
} from 'react-router';
import {
  keepPreviousData,
  skipToken,
  useInfiniteQuery,
  useIsFetching,
  useIsMutating,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query';
import { Trans, useTranslation } from 'react-i18next';

import i18n from '../i18n';
import apiClient from '../utils/axios';
import { queryClient } from '../api/queryClient';
import { useAuth } from '../context/AuthContext';
import { usePortalTarget } from './portal';
import { HOST_API_GLOBAL, HOST_API_VERSION } from './types';

const createdHostApi = Object.freeze({
  apiVersion: HOST_API_VERSION,
  React: Object.freeze({
    Activity,
    Children,
    Component,
    Fragment,
    Profiler,
    PureComponent,
    StrictMode,
    Suspense,
    cloneElement,
    createContext,
    createElement,
    createRef,
    forwardRef,
    isValidElement,
    lazy,
    memo,
    startTransition,
    use,
    useActionState,
    useCallback,
    useContext,
    useDebugValue,
    useDeferredValue,
    useEffect,
    useEffectEvent,
    useId,
    useImperativeHandle,
    useInsertionEffect,
    useLayoutEffect,
    useMemo,
    useOptimistic,
    useReducer,
    useRef,
    useState,
    useSyncExternalStore,
    useTransition,
    version: reactVersion,
  }),
  ReactDOM: Object.freeze({ createPortal, flushSync, useFormStatus, version: reactDomVersion }),
  jsxRuntime: Object.freeze({ Fragment: JsxFragment, jsx, jsxs }),
  router: Object.freeze({
    Link,
    NavLink,
    Navigate,
    Outlet,
    Route,
    Routes,
    createSearchParams,
    generatePath,
    matchPath,
    resolvePath,
    useHref,
    useLocation,
    useMatch,
    useNavigate,
    useOutletContext,
    useParams,
    useResolvedPath,
    useSearchParams,
  }),
  reactQuery: Object.freeze({
    keepPreviousData,
    skipToken,
    useInfiniteQuery,
    useIsFetching,
    useIsMutating,
    useMutation,
    useQueries,
    useQuery,
    useQueryClient,
  }),
  reactI18next: Object.freeze({ Trans, useTranslation }),
  /** The shell's i18next instance (language, plugin namespaces). */
  i18n,
  /** The shell's axios instance: session cookie, CSRF header, 401 refresh. */
  apiClient,
  /** The shell's query client (the one behind `QueryClientProvider`). */
  queryClient,
  /** The shell's auth hook: user, permissions, feature flags. */
  useAuth,
  /**
   * The element a plugin page must portal into (dialogs, menus, toasts). It
   * sits directly below `document.body` and carries the plugin's scope
   * attribute, so the plugin's stylesheet applies there; a portal straight
   * into `document.body` is outside the scope and gets none of it.
   */
  usePortalTarget,
});

export type HostApi = typeof createdHostApi;

declare global {
  // eslint-disable-next-line no-var
  var __RENFIELD_PLUGIN_HOST__: HostApi | undefined;
}

/**
 * The host API object -- in production the one created above.
 *
 * In development a hot reload evaluates this module again and creates a new
 * object, while the global still holds the first evaluation's and can be
 * neither replaced nor removed: publishing the new one would throw "Cannot
 * redefine property" and break every plugin load until a full page reload. So
 * a development build adopts the object that is already published. (Edits to
 * this module therefore take effect on the next full reload.)
 *
 * The adoption is compiled out of a production build (`import.meta.env.DEV`
 * is a build-time constant there), which evaluates this module once: whatever
 * occupies the global before the shell published it is never taken over.
 */
export const hostApi: HostApi = (import.meta.env.DEV && globalThis[HOST_API_GLOBAL]) || createdHostApi;

/**
 * Publishes the host API under a read-only global. A plugin's shim modules
 * read it while the plugin module is evaluated, so this must run before the
 * import. Idempotent, also across a development hot reload; the property can
 * be neither replaced nor removed.
 */
export function installHostApi(): HostApi {
  if (globalThis[HOST_API_GLOBAL] !== hostApi) {
    Object.defineProperty(globalThis, HOST_API_GLOBAL, {
      value: hostApi,
      writable: false,
      configurable: false,
      enumerable: false,
    });
  }
  return hostApi;
}
