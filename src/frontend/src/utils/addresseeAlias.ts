// Client mirror of the server's alias fold (#1850,
// services/document_addressee.normalize_name + alias_key): NFKC, case folded,
// punctuation to blanks, underscores to blanks, salutations and titles dropped.
// An alias needs at least two words AFTER that fold -- "Herr Muster" is one.
// Keep the salutation list in step with `_SALUTATIONS` on the server.

const SALUTATIONS = new Set([
  'herr', 'herrn', 'frau', 'dr', 'prof', 'professor', 'mr', 'mrs', 'ms', 'miss',
  'signor', 'signora', 'sig', 'monsieur', 'madame', 'mme',
]);

const NON_NAME = /[^\p{L}\p{M}\p{N}_\s-]/gu;

/** The matching form of an alias, or '' when it is too weak to match on. */
export function aliasKey(alias: string): string {
  const folded = alias.normalize('NFKC').toLocaleLowerCase().replace(NON_NAME, ' ').replace(/_/g, ' ');
  const tokens = folded.split(/\s+/).filter((token) => token.length > 0 && !SALUTATIONS.has(token));
  return tokens.length >= 2 ? tokens.join(' ') : '';
}

/** The server's refusal codes for an alias (pydantic "Value error, <code>"). */
export const ALIAS_ERROR_CODES = ['alias_needs_two_words', 'alias_too_long'] as const;
export type AliasErrorCode = (typeof ALIAS_ERROR_CODES)[number];

export function aliasErrorCode(message: string | undefined): AliasErrorCode | null {
  if (!message) return null;
  return ALIAS_ERROR_CODES.find((code) => message.includes(code)) ?? null;
}
