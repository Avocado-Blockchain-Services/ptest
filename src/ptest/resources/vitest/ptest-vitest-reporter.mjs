// ptest's vitest reporter (spec R6.8). Plain ESM, Node stdlib only.
//
// Loads from the session directory, writes one JSON document to
// $PTEST_VITEST_REPORT, and never throws into vitest: only an absolute
// report path is ever written, and any error is written as
// {"error": "<text>"} instead.
import { writeFileSync } from 'node:fs';

function suiteTitles(test) {
  const titles = [];
  let parent = test.parent;
  while (parent && parent.type === 'suite') {
    titles.unshift(parent.name);
    parent = parent.parent;
  }
  return titles;
}

function testEntries(testModule) {
  const tests = [];
  for (const test of testModule.children.allTests()) {
    const diagnostic = test.diagnostic ? test.diagnostic() : undefined;
    tests.push({
      titles: [...suiteTitles(test), test.name],
      state: test.result().state,
      duration: diagnostic?.duration ?? null,
    });
  }
  return tests;
}

function isAbsoluteReport(out) {
  return typeof out === 'string' && out !== '' && out.startsWith('/');
}

export default class PtestReporter {
  onTestRunEnd(testModules) {
    const out = process.env.PTEST_VITEST_REPORT;
    if (!isAbsoluteReport(out)) return;
    try {
      const files = [];
      for (const testModule of testModules ?? []) {
        files.push({
          moduleId: testModule.moduleId,
          state: testModule.state(),
          diagnostic: testModule.diagnostic(),
          tests: testEntries(testModule),
        });
      }
      writeFileSync(out, JSON.stringify({ version: 1, files }));
    } catch (error) {
      try {
        writeFileSync(out, JSON.stringify({ error: String(error) }));
      } catch {
        // Never throw into vitest, even when the error document fails.
      }
    }
  }
}
