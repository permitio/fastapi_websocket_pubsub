import { readFileSync } from 'node:fs';
import { InputError } from '#ci/input-error.ts';

export interface PythonFinding {
  readonly severity: 'unknown';
  readonly name: string;
  readonly id: string;
}

function object(value: unknown): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new InputError('Invalid pip-audit report structure.');
  }
  return value as Record<string, unknown>;
}

function text(value: unknown): string {
  if (typeof value !== 'string' || !value.trim()) {
    throw new InputError('A pip-audit entry is missing a required field.');
  }
  return value;
}

/** Reject partial scans. pip-audit reports advisory IDs without a severity. */
export function parsePython(value: unknown, status?: number): PythonFinding[] {
  const report = object(value);
  const { dependencies } = report;
  if ('error' in report || !Array.isArray(dependencies) || dependencies.length === 0) {
    throw new InputError('No complete pip-audit results. Check the exported requirements.');
  }
  const findings: PythonFinding[] = [];
  for (const record of dependencies) {
    const dependency = object(record);
    const vulnerabilities = dependency['vulns'];
    if ('skip_reason' in dependency || !Array.isArray(vulnerabilities)) {
      throw new InputError('pip-audit did not check every dependency.');
    }
    const name = text(dependency['name']);
    text(dependency['version']);
    for (const item of vulnerabilities) {
      findings.push({ name, severity: 'unknown', id: text(object(item)['id']) });
    }
  }
  if (status !== undefined && status !== (findings.length === 0 ? 0 : 1)) {
    throw new InputError('The pip-audit exit code disagrees with its report.');
  }
  return findings;
}

if (import.meta.main) {
  try {
    const [path, status] = process.argv.slice(2);
    if (!path || !status) throw new InputError('Provide the pip-audit report and exit status.');
    const results = parsePython(JSON.parse(readFileSync(path, 'utf8')), Number(status));
    if (results.length > 0) {
      console.error('Found Python advisories. Review the pip-audit report.');
      for (const { name, id } of results) console.error(JSON.stringify({ name, id }));
      process.exitCode = 1;
    } else {
      console.log('No Python advisories found.');
    }
  } catch (error) {
    console.error(error instanceof InputError ? error.message : 'Cannot read pip-audit report.');
    process.exitCode = 2;
  }
}
