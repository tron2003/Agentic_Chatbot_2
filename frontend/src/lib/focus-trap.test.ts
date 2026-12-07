import { afterEach, describe, expect, it } from 'vitest';
import { isTopLayer, nextTabIndex, openLayerCount, popLayer, pushLayer } from './focus-trap';

describe('nextTabIndex', () => {
  it('wraps from the last control to the first, and back', () => {
    expect(nextTabIndex(2, 3, false)).toBe(0);
    expect(nextTabIndex(0, 3, true)).toBe(2);
  });

  it('lets the browser move inside the layer', () => {
    expect(nextTabIndex(0, 3, false)).toBeNull();
    expect(nextTabIndex(2, 3, true)).toBeNull();
  });

  it('brings focus back in from outside', () => {
    expect(nextTabIndex(-1, 3, false)).toBe(0);
    expect(nextTabIndex(-1, 3, true)).toBe(2);
  });

  it('does nothing with no controls', () => {
    expect(nextTabIndex(-1, 0, false)).toBeNull();
  });
});

describe('layers', () => {
  const a = Symbol('sheet');
  const b = Symbol('dialog');
  afterEach(() => {
    popLayer(a);
    popLayer(b);
  });

  it('only the newest layer gets the keyboard', () => {
    pushLayer(a);
    expect(isTopLayer(a)).toBe(true);
    pushLayer(b);
    expect(isTopLayer(a)).toBe(false);
    expect(isTopLayer(b)).toBe(true);
    popLayer(b);
    expect(isTopLayer(a)).toBe(true);
  });

  it('closing an older layer first keeps the newer one on top', () => {
    pushLayer(a);
    pushLayer(b);
    popLayer(a);
    expect(isTopLayer(b)).toBe(true);
    expect(openLayerCount()).toBe(1);
  });

  it('pushing twice counts once', () => {
    pushLayer(a);
    pushLayer(a);
    expect(openLayerCount()).toBe(1);
  });
});
