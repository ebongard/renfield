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
  // `:root::selection`, `:root::view-transition-old(x)`: a pseudo-element of
  // the document. Nothing can follow it, and left alone it styles the shell.
  if (trimmed.slice(0, end).includes('::')) {
    throw new Error(`"${trimmed}": a pseudo-element of the document cannot be limited to a plugin page`);
  }
  const rest = trimmed.slice(end).trim();
  // `:root > .x` -> `:root :where(...) > .x`: still only inside the scope.
  return rest ? `${trimmed.slice(0, end)} ${scope} ${rest}` : `${trimmed.slice(0, end)} ${scope}`;
}

/**
 * A token block: `:root, :host` holding nothing but custom properties, in the
 * token layer -- directly, as Tailwind emits it, or inside a condition
 * (`@media`, `@supports`) there. Anything else on `:root` is a rule on the
 * document and gets scoped.
 */
function isTokenBlock(rule) {
  if (!rule.selectors.every((selector) => TOKEN_SELECTOR.test(selector.trim()))) return false;
  if (!rule.nodes.every((node) => node.type === 'comment' || (node.type === 'decl' && node.prop.startsWith('--')))) {
    return false;
  }
  return hasAncestor(
    rule,
    (node) => node.type === 'atrule' && node.name === 'layer' && node.params.trim() === TOKEN_LAYER,
  );
}

function escapeRegExp(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

// Words that mean something else in an `animation` value. A keyframe of such a
// name cannot be told from the keyword when the references are rewritten.
const ANIMATION_KEYWORDS = new Set([
  'none', 'infinite', 'normal', 'reverse', 'alternate', 'alternate-reverse', 'forwards', 'backwards',
  'both', 'running', 'paused', 'linear', 'ease', 'ease-in', 'ease-out', 'ease-in-out', 'step-start',
  'step-end', 'initial', 'inherit', 'unset', 'revert', 'revert-layer', 'auto',
]);

/** A keyframe name as written after `@keyframes`, without the quotes of the string form. */
function keyframeName(params) {
  const name = params.trim();
  const quoted = /^(["'])(.*)\1$/.exec(name);
  return quoted ? quoted[2] : name;
}

/**
 * Renames the stylesheet's keyframes into the plugin's namespace, references
 * included. A name the rewrite could not handle unambiguously fails the build.
 */
function prefixKeyframes(root, pluginId) {
  const prefix = `${pluginId}-`;
  const declared = new Set();
  root.walkAtRules(KEYFRAMES, (atRule) => declared.add(keyframeName(atRule.params)));
  const renamed = new Map();
  root.walkAtRules(KEYFRAMES, (atRule) => {
    const name = keyframeName(atRule.params);
    if (!name) return;
    if (!/^-?[A-Za-z_][\w-]*$/.test(name) || ANIMATION_KEYWORDS.has(name.toLowerCase())) {
      throw atRule.error(
        `@keyframes "${name}": use a plain name that is no animation keyword (it is prefixed with "${prefix}")`,
      );
    }
    if (name.startsWith(prefix)) {
      atRule.params = name;
      return;
    }
    if (declared.has(prefix + name)) {
      throw atRule.error(`@keyframes "${name}" and "${prefix}${name}" would both be named "${prefix}${name}"`);
    }
    renamed.set(name, prefix + name);
    atRule.params = prefix + name;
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
