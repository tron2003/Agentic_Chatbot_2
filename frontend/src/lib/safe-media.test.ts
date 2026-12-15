import { describe, expect, it } from 'vitest';
import { isOpenableUrl, isSafeImageSrc } from './safe-media';

const ORIGIN = 'https://reittia.onrender.com';

describe('isSafeImageSrc', () => {
  it('loads pictures that stay on this site', () => {
    expect(isSafeImageSrc('/api/documents/abc/preview.png', ORIGIN)).toBe(true);
    expect(isSafeImageSrc('https://reittia.onrender.com/assets/logo.svg', ORIGIN)).toBe(true);
    expect(isSafeImageSrc('chart.png', ORIGIN)).toBe(true);
    expect(isSafeImageSrc('data:image/png;base64,iVBORw0KGgo=', ORIGIN)).toBe(true);
    expect(isSafeImageSrc(`blob:${ORIGIN}/7c1d-42`, ORIGIN)).toBe(true);
  });

  it('never loads a picture from another site by itself', () => {
    // The classic injected exfiltration image: the query string carries the user's data.
    expect(isSafeImageSrc('https://attacker.example/p.png?q=my%20salary%20is%20...', ORIGIN)).toBe(false);
    expect(isSafeImageSrc('http://reittia.onrender.com/x.png', ORIGIN)).toBe(false); // another scheme is another origin
    expect(isSafeImageSrc('//attacker.example/p.png', ORIGIN)).toBe(false); // protocol-relative
    expect(isSafeImageSrc('https://reittia.onrender.com.attacker.example/p.png', ORIGIN)).toBe(false);
    expect(isSafeImageSrc('https://user@attacker.example/p.png', ORIGIN)).toBe(false);
    expect(isSafeImageSrc('blob:https://attacker.example/1', ORIGIN)).toBe(false);
    expect(isSafeImageSrc('data:text/html;base64,PHNjcmlwdD4=', ORIGIN)).toBe(false);
    expect(isSafeImageSrc('  ', ORIGIN)).toBe(false);
    expect(isSafeImageSrc(undefined, ORIGIN)).toBe(false);
  });
});

describe('isOpenableUrl', () => {
  it('offers only http and https as links', () => {
    expect(isOpenableUrl('https://attacker.example/p.png')).toBe(true);
    expect(isOpenableUrl('javascript:alert(1)')).toBe(false);
    expect(isOpenableUrl('data:image/png;base64,AAA')).toBe(false);
    expect(isOpenableUrl('/relative')).toBe(false);
  });
});
