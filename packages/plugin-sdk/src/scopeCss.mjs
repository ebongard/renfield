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
 * `:root` and `:host` get no exemption outside that token block. They name
 * the document, not the plugin: `:root .card{display:none}` would hide the
 * shell's cards, an unlayered `:root{font-size:30px}` would resize the shell.
 * The scope is inserted right after the leading `:root`/`:host` compound, so
 * `:root .card` becomes `:root :where(...) .card` and a bare `:root{...}` a
 * rule on the plugin's own element -- state on the document element
 * (`:root.dark .x`) keeps working, and no selector loses specificity.
 *
 * Keyframes: their names are global, so a plugin's `@keyframes pulse-slow`
 * would replace the shell's animation of that name. Every keyframe the
 * stylesheet declares is renamed to `<plugin id>-<name>` (unless it already
 * carries that prefix), and the references to it in the same stylesheet --
 * `animation`, `animation-name` and Tailwind's `--animate-*` tokens -- are
 * rewritten with it. `@font-face` and `@property` stay global: see the SDK's
 * README.
 *
 * Left untouched: `@property`, `@font-face`, the bodies of `@keyframes` and
 * rules nested inside another rule (they inherit the parent's scope).
 */
import { PLUGIN_ROOT_ATTRIBUTE, TOKEN_LAYER } from './contract.mjs';

const DOCUMENT_SELECTOR = /^:(root|host)(?![\w-])/;
const TOKEN_SELECTOR = /^:(root|host)$/;
const KEYFRAMES = /^(-\w+-)?keyframes$/;
const ANIMATION_PROPERTY = /^(-\w+-)?animation(-name)?$|^--animate-/;

function hasAncestor(node, predicate) {
  for (let parent = node.parent; parent; parent = parent.parent) {
    if (predicate(parent)) return true;
  }
  return false;
}

/**
 * Length of the leading compound selector: up to the first whitespace or
 * combinator outside brackets, parentheses and strings.
 */
function leadingCompoundLength(selector) {
  let depth = 0;
  let quote = null;
  for (let i = 0; i < selector.length; i += 1) {
    const char = selector[i];
    if (char === '\\') {
      i += 1;
    } else if (quote) {
      if (char === quote) quote = null;
    } else if (char === '"' || char === "'") {
      quote = char;
    } else if (char === '(' || char === '[') {
      depth += 1;
    } else if (char === ')' || char === ']') {
      depth -= 1;
    } else if (depth === 0 && /[\s>+~]/.test(char)) {
      return i;
    }
  }
  return selector.length;
}

/** `selector` limited to the plugin's element and what lies below it. */
function scopeSelector(selector, scope) {
  const trimmed = selector.trim();
  if (!DOCUMENT_SELECTOR.test(trimmed)) return `${scope} ${trimmed}`;
  const end = leadingCompoundLength(trimmed);
  const rest = trimmed.slice(end).trim();
  // `:root > .x` -> `:root :where(...) > .x`: still only inside the scope.
  return rest ? `${trimmed.slice(0, end)} ${scope} ${rest}` : `${trimmed.slice(0, end)} ${scope}`;
}

/** The token block Tailwind emits: `:root, :host` directly in the token layer. */
function isTokenBlock(rule) {
  const parent = rule.parent;
  return (
    parent?.type === 'atrule' &&
    parent.name === 'layer' &&
    parent.params.trim() === TOKEN_LAYER &&
    rule.selectors.every((selector) => TOKEN_SELECTOR.test(selector.trim()))
  );
}

function escapeRegExp(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/** Renames the stylesheet's keyframes into the plugin's namespace, references included. */
function prefixKeyframes(root, pluginId) {
  const renamed = new Map();
  root.walkAtRules(KEYFRAMES, (atRule) => {
    const name = atRule.params.trim();
    if (!name || name.startsWith(`${pluginId}-`)) return;
    const prefixed = `${pluginId}-${name}`;
    renamed.set(name, prefixed);
    atRule.params = prefixed;
  });
  if (renamed.size === 0) return;
  const names = [...renamed.keys()].map(escapeRegExp).join('|');
  const reference = new RegExp(`(^|[\\s,])(${names})(?=$|[\\s,;!])`, 'g');
  root.walkDecls(ANIMATION_PROPERTY, (decl) => {
    decl.value = decl.value.replace(reference, (_match, before, name) => `${before}${renamed.get(name)}`);
  });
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
      prefixKeyframes(root, pluginId);
      root.walkRules((rule) => {
        if (hasAncestor(rule, (node) => node.type === 'rule')) return;
        if (hasAncestor(rule, (node) => node.type === 'atrule' && KEYFRAMES.test(node.name))) return;
        if (isTokenBlock(rule)) return;
        rule.selectors = rule.selectors.map((selector) => scopeSelector(selector, scope));
      });
    },
  };
}
scopeCss.postcss = true;
