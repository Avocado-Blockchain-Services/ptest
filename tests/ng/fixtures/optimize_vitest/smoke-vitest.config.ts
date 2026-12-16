import { defineConfig } from 'vitest/config';
import thresholds from './coverage-thresholds';

export default defineConfig({
  test: {
    include: ['src/**/*.test.ts'],
    coverage: {
      enabled: process.env.COVERAGE === '1',
      provider: 'v8',
      include: ['src/math.ts'],
      thresholds,
    },
  },
});
