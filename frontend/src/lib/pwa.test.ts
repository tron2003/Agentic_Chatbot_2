import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { buttonClasses } from '@/components/ui/Button';
import { shouldRegister } from './pwa';

const publicDir = path.resolve(import.meta.dirname, '../../public');

describe('installable web app', () => {
  it('registers the service worker only in production builds that support it', () => {
    const nav = { serviceWorker: {} } as unknown as Navigator;
    expect(shouldRegister(true, nav)).toBe(true);
    expect(shouldRegister(false, nav)).toBe(false);
    expect(shouldRegister(true, {} as Navigator)).toBe(false);
    expect(shouldRegister(true, undefined)).toBe(false);
  });

  it('has a manifest with the icons browsers need to install it', () => {
    const manifest = JSON.parse(readFileSync(path.join(publicDir, 'manifest.webmanifest'), 'utf8'));
    expect(manifest.display).toBe('standalone');
    expect(manifest.start_url).toBe('/');
    const sizes = manifest.icons.filter((i: { type: string }) => i.type === 'image/png').map((i: { sizes: string }) => i.sizes);
    expect(sizes).toEqual(expect.arrayContaining(['192x192', '512x512']));
    expect(manifest.icons.some((i: { purpose: string }) => i.purpose === 'maskable')).toBe(true);
  });

  it('never caches personal data from the API', () => {
    const sw = readFileSync(path.join(publicDir, 'sw.js'), 'utf8');
    for (const prefix of ["'/api/'", "'/v1/'", "'/mcp'"]) expect(sw).toContain(prefix);
    expect(sw).toContain('text/event-stream');
  });
});

describe('Button', () => {
  it('builds classes from the variant, size and width', () => {
    const primary = buttonClasses('primary', 'md', true);
    expect(primary).toContain('bg-accent');
    expect(primary).toContain('text-ui');
    expect(primary).toContain('w-full');
    expect(primary).toContain('rounded-control');
    expect(buttonClasses('danger', 'sm')).toContain('hover:text-danger');
    expect(buttonClasses('quiet', 'sm')).not.toContain('w-full');
  });
});
