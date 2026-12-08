import { describe, expect, it } from 'vitest';
import { legalViewFromPath } from './auth';

describe('legalViewFromPath', () => {
  it('opens the public pages for anyone, with or without a trailing slash', () => {
    expect(legalViewFromPath('/privacy')).toBe('privacy');
    expect(legalViewFromPath('/terms/')).toBe('terms');
    expect(legalViewFromPath('/delete-account')).toBe('delete-account');
  });

  it('leaves every other path to the sign-in gate', () => {
    expect(legalViewFromPath('/')).toBeNull();
    expect(legalViewFromPath('/signin')).toBeNull();
    expect(legalViewFromPath('/privacy-policy')).toBeNull();
    expect(legalViewFromPath('/delete-account/now')).toBeNull();
  });
});
