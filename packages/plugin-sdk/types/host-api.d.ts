/**
 * Types of the host API, version 1: what the Renfield shell lends to a plugin
 * page (the shell's side is `src/frontend/src/plugins/hostApi.ts`).
 *
 * These are declarations for plugin authors, written against the public types
 * of the lent libraries so that a plugin repository does not have to compile
 * the shell's sources. A type test in the Renfield tree fails when they and
 * the shell's object drift apart.
 *
 * The member lists mirror `src/frontend/src/plugins/sdk/host-exports.json`.
 * Importing anything else from a lent library fails the plugin's build.
 */
import type * as ReactLibrary from 'react';
import type * as ReactDomLibrary from 'react-dom';
import type * as JsxRuntimeLibrary from 'react/jsx-runtime';
import type * as RouterLibrary from 'react-router';
import type * as ReactQueryLibrary from '@tanstack/react-query';
import type * as ReactI18nextLibrary from 'react-i18next';
import type { i18n as I18nInstance } from 'i18next';
import type { AxiosInstance } from 'axios';

export type HostReactMembers =
  | 'Activity' | 'Children' | 'Component' | 'Fragment' | 'Profiler' | 'PureComponent' | 'StrictMode' | 'Suspense'
  | 'cloneElement' | 'createContext' | 'createElement' | 'createRef' | 'forwardRef' | 'isValidElement' | 'lazy'
  | 'memo' | 'startTransition' | 'use' | 'useActionState' | 'useCallback' | 'useContext' | 'useDebugValue'
  | 'useDeferredValue' | 'useEffect' | 'useEffectEvent' | 'useId' | 'useImperativeHandle' | 'useInsertionEffect'
  | 'useLayoutEffect' | 'useMemo' | 'useOptimistic' | 'useReducer' | 'useRef' | 'useState'
  | 'useSyncExternalStore' | 'useTransition' | 'version';

export type HostReactDomMembers = 'createPortal' | 'flushSync' | 'useFormStatus' | 'version';

export type HostJsxRuntimeMembers = 'Fragment' | 'jsx' | 'jsxs';

export type HostRouterMembers =
  | 'Link' | 'NavLink' | 'Navigate' | 'Outlet' | 'Route' | 'Routes'
  | 'createSearchParams' | 'generatePath' | 'matchPath' | 'resolvePath'
  | 'useHref' | 'useLocation' | 'useMatch' | 'useNavigate' | 'useOutletContext' | 'useParams'
  | 'useResolvedPath' | 'useSearchParams';

export type HostReactQueryMembers =
  | 'keepPreviousData' | 'skipToken'
  | 'useInfiniteQuery' | 'useIsFetching' | 'useIsMutating' | 'useMutation' | 'useQueries' | 'useQuery'
  | 'useQueryClient';

export type HostReactI18nextMembers = 'Trans' | 'useTranslation';

/** The signed-in user as a plugin page may rely on it. */
export interface HostUser {
  id: number;
  username: string;
  first_name?: string | null;
  last_name?: string | null;
  email?: string;
  is_active: boolean;
  /** Permission codes the user holds (through the role). */
  permissions?: string[];
}

/**
 * What `useAuth()` promises to a plugin page. The shell's hook returns more
 * (sign-in and sign-out, token access); those members are the shell's own
 * business and not part of the contract.
 */
export interface HostAuth {
  user: HostUser | null;
  /** True until the shell knows whether somebody is signed in. */
  loading: boolean;
  /** False on an instance without authentication: there is no user then. */
  authEnabled: boolean;
  isAuthenticated: boolean;
  features: Record<string, boolean>;
  isFeatureEnabled: (feature: string) => boolean;
  hasPermission: (permission: string) => boolean;
  hasAnyPermission: (permissions: string[]) => boolean;
  isAdmin: () => boolean;
}

export interface HostApi {
  /** Host API version of the running shell. */
  readonly apiVersion: number;
  readonly React: Readonly<Pick<typeof ReactLibrary, HostReactMembers>>;
  readonly ReactDOM: Readonly<Pick<typeof ReactDomLibrary, HostReactDomMembers>>;
  readonly jsxRuntime: Readonly<Pick<typeof JsxRuntimeLibrary, HostJsxRuntimeMembers>>;
  readonly router: Readonly<Pick<typeof RouterLibrary, HostRouterMembers>>;
  readonly reactQuery: Readonly<Pick<typeof ReactQueryLibrary, HostReactQueryMembers>>;
  readonly reactI18next: Readonly<Pick<typeof ReactI18nextLibrary, HostReactI18nextMembers>>;
  /** The shell's i18next instance (language, plugin namespaces). */
  readonly i18n: I18nInstance;
  /** The shell's axios instance: session cookie, CSRF header, 401 refresh. */
  readonly apiClient: AxiosInstance;
  /** The shell's query client (the one behind `QueryClientProvider`). */
  readonly queryClient: ReactQueryLibrary.QueryClient;
  /** The shell's auth hook. */
  readonly useAuth: () => HostAuth;
  /**
   * The element a plugin page must portal into (dialogs, menus, toasts). A
   * portal straight into `document.body` is outside the plugin's style scope.
   * Throws outside a plugin page.
   */
  readonly usePortalTarget: () => HTMLElement;
}

/** `meta` export of a plugin's entry module; the shell checks both fields. */
export interface PluginMeta {
  readonly id: string;
  readonly apiVersion: number;
}

/** `resources` export: translations per language, registered as namespace `plugin-<id>`. */
export type PluginResources = Record<string, Record<string, unknown>>;

/** What a plugin's entry module exports. */
export interface PluginModule {
  default: ReactLibrary.ComponentType;
  meta: PluginMeta;
  resources?: PluginResources;
}
