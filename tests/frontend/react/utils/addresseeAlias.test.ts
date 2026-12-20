/**
 * The client alias fold mirrors the server's (#1850,
 * services/document_addressee.alias_key): salutations and punctuation fold
 * away, two words must remain.
 */
import { describe, it, expect } from 'vitest';
import { aliasErrorCode, aliasKey } from '../../../../src/frontend/src/utils/addresseeAlias';

describe('aliasKey', () => {
  it('keeps two real words, folded', () => {
    expect(aliasKey('Familie  MUSTERFRAU')).toBe('familie musterfrau');
    expect(aliasKey('Erika Beispiel-Muster')).toBe('erika beispiel-muster');
    expect(aliasKey('Frau Dr. Erika Musterfrau')).toBe('erika musterfrau');
  });

  it('refuses what is one word after the fold', () => {
    expect(aliasKey('Herr Musterfrau')).toBe('');
    expect(aliasKey('Musterfrau')).toBe('');
    expect(aliasKey('Dr. Prof.')).toBe('');
    expect(aliasKey('   ')).toBe('');
  });

  it('reads the server refusal codes', () => {
    expect(aliasErrorCode('Value error, alias_needs_two_words')).toBe('alias_needs_two_words');
    expect(aliasErrorCode('Value error, alias_too_long')).toBe('alias_too_long');
    expect(aliasErrorCode('something else')).toBeNull();
    expect(aliasErrorCode(undefined)).toBeNull();
  });
});
