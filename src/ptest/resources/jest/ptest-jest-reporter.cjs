'use strict';
// ptest's jest reporter (spec J18.1). CommonJS, Node stdlib only.
//
// Loads from the session directory, writes one JSON document to
// $PTEST_JEST_REPORT, and never throws into jest: only an absolute report
// path is ever written, and any error is written as {"error": "<text>"}.
const { writeFileSync } = require('node:fs');

function isAbsoluteReport(out) {
  return typeof out === 'string' && out !== '' && out.startsWith('/');
}

function testEntries(file) {
  const tests = [];
  for (const test of file.testResults ?? []) {
    tests.push({
      titles: [...(test.ancestorTitles ?? []), test.title],
      status: test.status,
      duration: test.duration ?? null,
    });
  }
  return tests;
}

function fileEntry(f) {
  const p = f.perfStats ?? {};
  return {
    path: f.testFilePath,
    failed: f.numFailingTests > 0 || Boolean(f.testExecError) || Boolean(f.failureMessage),
    start: p.start ?? null,
    end: p.end ?? null,
    runtime: p.runtime ?? null,
    envStart: p.loadTestEnvironmentStart ?? null,
    tests: testEntries(f),
  };
}

class PtestJestReporter {
  onRunComplete(_contexts, results) {
    const out = process.env.PTEST_JEST_REPORT;
    if (!isAbsoluteReport(out)) return;
    try {
      const files = [];
      for (const f of results.testResults ?? []) {
        files.push(fileEntry(f));
      }
      writeFileSync(out, JSON.stringify({
        version: 1,
        failedTests: results.numFailedTests ?? 0,
        failedFiles: results.numFailedTestSuites ?? 0,
        files,
      }));
    } catch (error) {
      try {
        writeFileSync(out, JSON.stringify({ error: String(error) }));
      } catch {
        // Never throw into jest, even when the error document fails.
      }
    }
  }
}

module.exports = PtestJestReporter;
