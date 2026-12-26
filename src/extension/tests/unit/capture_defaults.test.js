import { describe, it, expect } from 'vitest';
import {
  DEFAULT_CAPTURE_MODE,
  CAPTURE_MODE_DOM_ONLY,
  CAPTURE_MODE_TRANSPORT_FIRST,
  CAPTURE_SOURCE_DOM
} from '../../src/shared/constants.js';

describe('Phase 0 Baseline', () => {
  it('CAPTURE_MODE default is transport_first (Phase 3 migration)', () => {
    expect(DEFAULT_CAPTURE_MODE).toBe(CAPTURE_MODE_TRANSPORT_FIRST);
  });

  it('CAPTURE_SOURCE_DOM should be dom_fallback', () => {
    expect(CAPTURE_SOURCE_DOM).toBe('dom_fallback');
  });
});
