import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { test } from 'node:test';

test('report public export changes and enforce 80% coverage only on changed statements', (context) => {
  const cwd = mkdtempSync(join(tmpdir(), 'coverage-'));
  context.after(() => rmSync(cwd, { recursive: true }));
  mkdirSync(join(cwd, 'example_pkg'));
  writeFileSync(join(cwd, 'pyproject.toml'), '[project]\nname = "example-pkg"\n');
  writeFileSync(join(cwd, 'example_pkg/__init__.py'), '__all__ = ["New"]\n');
  writeFileSync(
    join(cwd, 'git'),
    `#!/usr/bin/env bash
set -euo pipefail
case "$1" in
  show) echo 'from .old import Old' ;;
  diff) printf '%s\\n' '+++ example_pkg/example.py' '@@ -1 +2,5 @@' ;;
  *) exit 2 ;;
esac
`,
    { mode: 0o700 },
  );
  const check = (files: Record<string, unknown>) => {
    writeFileSync(join(cwd, 'coverage.json'), JSON.stringify({ files }));
    return spawnSync('python3', [resolve('.github/scripts/check-coverage.py'), 'coverage.json'], {
      cwd,
      encoding: 'utf8',
      env: { PATH: `${cwd}:${process.env['PATH']}` },
    });
  };
  const file = 'example_pkg/example.py';
  const result = check({ [file]: { executed_lines: [2, 3, 4, 5], missing_lines: [1, 6] } });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /Public exports added: \['New'\]/u);
  assert.match(result.stdout, /Breaking public export removals: \['Old'\]/u);
  assert.match(result.stdout, /covered: 4 of 5/u);
  const failed = check({ [file]: { executed_lines: [1, 2, 3, 4], missing_lines: [5, 6] } });
  assert.equal(failed.status, 1);
  assert.match(failed.stderr, /must be at least 80%/u);
  assert.match(check({ other: {} }).stderr, /omitted changed file/u);
  assert.match(check({}).stderr, /contains no files/u);
});
