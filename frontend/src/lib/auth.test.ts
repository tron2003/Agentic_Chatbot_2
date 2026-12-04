import { describe, expect, it } from 'vitest';
import { pathFor, viewFromPath } from './auth';

describe('public page routes', () => {
  it('maps paths to pages and back', () => {
    expect(viewFromPath('/')).toBe('landing');
    expect(viewFromPath('/signin')).toBe('signin');
    expect(viewFromPath('/signup')).toBe('signup');
    expect(viewFromPath('/verify')).toBe('verify');
    expect(viewFromPath('/reset')).toBe('reset');
    expect(viewFromPath('/somewhere-else')).toBe('landing');
    expect(pathFor('forgot')).toBe('/forgot');
  });
});
