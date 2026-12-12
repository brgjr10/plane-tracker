import { greatCirclePath, isPlausibleRoute } from './geo';

const lax = { latitude: 33.94, longitude: -118.41 };
const icn = { latitude: 37.46, longitude: 126.44 };
const jfk = { latitude: 40.64, longitude: -73.78 };

describe('greatCirclePath', () => {
  it('splits at the antimeridian instead of drawing across the map', () => {
    const segments = greatCirclePath(icn, lax);
    expect(segments.length).toBe(2);
    for (const segment of segments) {
      for (let i = 1; i < segment.length; i++) {
        expect(Math.abs(segment[i][1] - segment[i - 1][1])).toBeLessThan(180);
      }
    }
  });
});

describe('isPlausibleRoute', () => {
  it('accepts a position on the way and rejects one far off it', () => {
    expect(isPlausibleRoute(lax, { latitude: 39, longitude: -96 }, jfk)).toBeTrue();
    expect(isPlausibleRoute(lax, { latitude: 51, longitude: 0 }, jfk)).toBeFalse();
  });
});
