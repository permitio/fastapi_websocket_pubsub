import { readFile } from 'node:fs/promises';
import { InputError } from '#ci/input-error.ts';

const severityOrder = ['critical', 'high', 'moderate', 'low', 'info'] as const;

export interface Finding {
  readonly severity: (typeof severityOrder)[number];
  readonly name: string;
  readonly id: string;
}

function object(value: unknown): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new InputError('Invalid pnpm audit JSON structure.');
  }
  return value as Record<string, unknown>;
}

function finding(value: unknown): Finding {
  const item = object(value);
  const severity = severityOrder.find((level) => level === item['severity']);
  const name = item['module_name'];
  const id = item['github_advisory_id'] ?? item['id'];
  if (
    !severity ||
    typeof name !== 'string' ||
    !name.trim() ||
    !((typeof id === 'string' && id.trim()) || Number.isSafeInteger(id))
  ) {
    throw new InputError('Incomplete pnpm audit advisory.');
  }
  return { severity, name, id: String(id) };
}

/**
 * Fail closed on registry errors, empty scans and contradictory exit status.
 * Counts can include several vulnerable paths to the same package.
 */
export function parseAudit(data: unknown, exitCode?: number): Finding[] {
  const report = object(data);
  const metadata = object(report['metadata']);
  const total = metadata['totalDependencies'];
  if ('error' in report || typeof total !== 'number' || !Number.isSafeInteger(total) || total < 1) {
    throw new InputError('The pnpm audit report does not confirm a completed scan.');
  }
  const counts = object(metadata['vulnerabilities']);
  const findings = Object.values(object(report['advisories'])).map((item) => finding(item));
  for (const level of severityOrder) {
    const count = counts[level];
    const described = findings.filter((item) => item.severity === level).length;
    if (
      typeof count !== 'number' ||
      !Number.isSafeInteger(count) ||
      count < described ||
      (count > 0 && !described)
    ) {
      throw new InputError('Inconsistent pnpm audit severity counts.');
    }
  }
  if (exitCode !== undefined && exitCode !== (findings.length > 0 ? 1 : 0)) {
    throw new InputError('The pnpm audit exit code disagrees with the report.');
  }
  return findings.toSorted(
    (a, b) => severityOrder.indexOf(a.severity) - severityOrder.indexOf(b.severity),
  );
}

if (import.meta.main) {
  const [path, exitCode] = process.argv.slice(2);
  try {
    if (!path || !exitCode) throw new InputError('Expected pnpm audit report path and exit code.');
    const findings = parseAudit(JSON.parse(await readFile(path, 'utf8')), Number(exitCode));
    if (findings.length > 0) {
      console.error(
        `Found ${findings.length} advisories. Run pnpm audit for the affected versions.`,
      );
      process.exitCode = 1;
    } else {
      console.log('Completed the dependency audit. No advisories found.');
    }
  } catch (error) {
    console.error(error instanceof InputError ? error.message : 'Cannot read pnpm audit report.');
    process.exitCode = 2;
  }
}
