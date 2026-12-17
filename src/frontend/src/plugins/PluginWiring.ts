/**
 * Everything the shell needs to turn a plugin UI manifest into routes and
 * navigation entries -- as ONE lazily loaded chunk.
 *
 * `usePluginUi` imports this module only when the backend announces plugin
 * pages (`plugin_ui_enabled`). An instance without them never runs it.
 *
 * Unlike the page loader, this chunk IS in the service worker's precache: the
 * precached main chunk names it by hash, so after a rollout the old main chunk
 * a returning visitor is served must still find it (see vite.config.ts).
 */
export { parsePluginManifest } from './manifest';
export { pluginNavItems } from './nav';
export { pluginRoutes } from './routes';
