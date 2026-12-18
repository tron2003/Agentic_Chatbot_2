import { describe, expect, it } from 'vitest';
import { googleErrorFromUrl, googleStartUrl, pathFor, viewFromPath } from './auth';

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

describe('Google sign-in', () => {
  it('only ever returns to a page of this site', () => {
    expect(googleStartUrl('/')).toBe('/api/auth/google/start?next=%2F');
    expect(googleStartUrl('/#/c/abc')).toBe('/api/auth/google/start?next=%2F%23%2Fc%2Fabc');
    expect(googleStartUrl('https://evil.example')).toBe('/api/auth/google/start?next=%2F');
    expect(googleStartUrl('//evil.example')).toBe('/api/auth/google/start?next=%2F');
  });

  it('turns the error the server sends back into words', () => {
    expect(googleErrorFromUrl('')).toBeNull();
    expect(googleErrorFromUrl('?google_error=cancelled')).toBe('Google sign-in was cancelled.');
    expect(googleErrorFromUrl('?google_error=something-new')).toMatch(/didn’t work this time/);
  });
});
