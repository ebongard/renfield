/**
 * PostCSS plugin: scope a plugin's stylesheet to the plugin's root element
 * (issue #1742).
 *
 * Why: the plugin's stylesheet is a second, separately compiled Tailwind
 * output in the same document as the shell's. Both define utilities such as
 * `.bg-white` with equal specificity in the same cascade layer, and Tailwind
 * relies on SOURCE ORDER inside that layer (`.dark:bg-gray-800` after
 * `.bg-white`). The plugin's copy of `.bg-white` arrives after the shell's
 * `.dark:bg-gray-800` and would win on every shell element carrying both --
 * the shell would turn white in dark mode as soon as a plugin page was opened.
 *
 * How: every rule is prefixed with `:where([data-renfield-plugin="<id>"])`.
 * The rules then only match inside the element the shell wraps the plugin page
 * in; `:where()` adds no specificity, so the order inside the plugin's own
 * stylesheet keeps deciding between the plugin's utilities.
 *
 * Consequence for portals: UI a plugin renders outside its page element (a
 * dialog, a menu, a toast portalled to `document.body`) is outside the scope
 * and gets none of these rules. A plugin must portal into the element the
 * host API's `usePortalTarget()` returns: a child of `document.body` that
 * carries the same attribute.
 *
 * Design tokens: the values of the tokens the plugin uses stay on `:root`,
 * but move from Tailwind's `theme` layer into `renfield-plugin-tokens`, a layer
 * the shell declares before all others. There they are fallbacks: they apply
 * to tokens the shell's stylesheet does not emit, and lose against every token
 * it does. Left in `theme`, a plugin built against older tokens would recolor
 * the whole shell, and the shell's edition overrides would not reach the plugin.
 *
 * Left untouched: `@property`, `@keyframes` and rules nested inside another
 * rule (they inherit the parent's scope).
 */
import { PLUGIN_ROOT_ATTRIBUTE, TOKEN_LAYER } from './contract.mjs';

const GLOBAL_SELECTOR = /^(:root|:host)\b/;

function hasAncestor(node, predicate) {
  for (let parent = node.parent; parent; parent = parent.parent) {
    if (predicate(parent)) return true;
  }
  return false;
}

/** @param {{ pluginId: string }} options */
export function scopeCss({ pluginId }) {
  const scope = `:where([${PLUGIN_ROOT_ATTRIBUTE}="${pluginId}"])`;
  return {
    postcssPlugin: 'renfield-plugin-scope',
    OnceExit(root) {
      root.walkAtRules('layer', (layer) => {
        if (layer.nodes && layer.params.trim() === 'theme') layer.params = TOKEN_LAYER;
      });
      root.walkRules((rule) => {
        if (hasAncestor(rule, (node) => node.type === 'rule')) return;
        if (hasAncestor(rule, (node) => node.type === 'atrule' && /keyframes$/.test(node.name))) return;
        rule.selectors = rule.selectors.map((selector) =>
          GLOBAL_SELECTOR.test(selector.trim()) ? selector : `${scope} ${selector}`,
        );
      });
    },
  };
}
scopeCss.postcss = true;
