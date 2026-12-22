import { describe, expect, it } from 'vitest';
import { formatVideoDuration, formatVideoInfo } from './videoInfo';

describe('formatVideoDuration', () => {
  it.each([
    [0, '0:00'],
    [7.4, '0:07'],
    [59.7, '1:00'],
    [754, '12:34'],
    [3723, '1:02:03'],
  ])('%s s is %s', (seconds, text) => {
    expect(formatVideoDuration(seconds)).toBe(text);
  });
});

describe('formatVideoInfo', () => {
  it('joins what is known', () => {
    const dimensions = { width: 640, height: 360 };
    expect(formatVideoInfo({ dimensions, duration: 5 })).toBe('640 \u00d7 360 \u00b7 0:05');
    expect(formatVideoInfo({ dimensions, duration: null })).toBe('640 \u00d7 360');
    expect(formatVideoInfo({ dimensions: null, duration: 5 })).toBe('0:05');
    expect(formatVideoInfo({ dimensions: null, duration: null })).toBe('');
  });
});
