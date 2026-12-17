/**
 * Type test: the SDK's declarations of the host API (packages/plugin-sdk/types)
 * against the object the shell really publishes (src/frontend/src/plugins/hostApi.ts).
 *
 * Compiled with the sample plugin (`tsc -p tests/frontend/plugin-sample`), run
 * by tests/frontend/react/plugins/sdk.test.ts. Nothing here is executed.
 *
 *  - Each lent library must match EXACTLY: a member the shell lends but the
 *    SDK does not declare could not be used from TypeScript, and a declared
 *    member the shell does not lend would be `undefined` at runtime.
 *  - Everything else must be PROVIDED by the shell: the SDK may promise less
 *    than the shell has (it does for `useAuth`), never more.
 */
import type { HostApi as ShellHostApi } from '../../../../src/frontend/src/plugins/hostApi';
import type { PluginModule as ShellPluginModule } from '../../../../src/frontend/src/plugins/types';
import type { HostApi, PluginModule } from '../../../../packages/plugin-sdk/types';

type Exact<A, B> = [A] extends [B] ? ([B] extends [A] ? true : false) : false;
type Provides<Shell, Sdk> = [Shell] extends [Sdk] ? true : false;

type Checks = [
  Exact<keyof ShellHostApi, keyof HostApi>,
  Exact<ShellHostApi['React'], HostApi['React']>,
  Exact<ShellHostApi['ReactDOM'], HostApi['ReactDOM']>,
  Exact<ShellHostApi['jsxRuntime'], HostApi['jsxRuntime']>,
  Exact<ShellHostApi['router'], HostApi['router']>,
  Exact<ShellHostApi['reactQuery'], HostApi['reactQuery']>,
  Exact<ShellHostApi['reactI18next'], HostApi['reactI18next']>,
  Provides<ShellHostApi, HostApi>,
  Exact<keyof ShellPluginModule, keyof PluginModule>,
  Provides<PluginModule, ShellPluginModule>,
];

/** Fails to compile, naming the position, as soon as one check is `false`. */
export const hostContractHolds: Checks = [true, true, true, true, true, true, true, true, true, true];
