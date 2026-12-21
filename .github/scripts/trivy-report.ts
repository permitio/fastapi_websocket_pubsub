import type { Finding } from '#ci/pnpm-audit.ts';
import type { PythonFinding } from '#ci/python-audit.ts';
import { InputError } from '#ci/slack.ts';

const levels = {
  CRITICAL: 'critical',
  HIGH: 'high',
  MEDIUM: 'moderate',
  LOW: 'low',
  UNKNOWN: 'unknown',
} as const;

function object(value: unknown): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new InputError('Invalid Trivy report structure.');
  }
  return value as Record<string, unknown>;
}

function finding(value: unknown): Finding | PythonFinding {
  const { PkgName: name, VulnerabilityID: id, Severity: level } = object(value);
  if (
    typeof name !== 'string' ||
    !name.trim() ||
    typeof id !== 'string' ||
    !id.trim() ||
    typeof level !== 'string' ||
    !Object.hasOwn(levels, level)
  ) {
    throw new InputError('Invalid Trivy finding.');
  }
  return { name, id, severity: levels[level as keyof typeof levels] };
}

/** Require locked and consumer dependency trees even when Trivy finds no vulnerabilities. */
export function parseTrivy(value: unknown): (Finding | PythonFinding)[] {
  const { SchemaVersion: version, Results: results } = object(value);
  if (version !== 2 || !Array.isArray(results)) {
    throw new InputError('Expected a complete Trivy v2 report.');
  }
  const targets = new Map([
    ['uv.lock', 'uv'],
    ['lowest-direct/requirements.txt', 'pip'],
    ['highest/requirements.txt', 'pip'],
    ['.github/scripts/pnpm-lock.yaml', 'pnpm'],
  ]);
  const findings: (Finding | PythonFinding)[] = [];
  for (const item of results) {
    const {
      Target: target,
      Type: type,
      Packages: packages,
      Vulnerabilities: records,
    } = object(item);
    if (
      typeof target !== 'string' ||
      typeof type !== 'string' ||
      targets.get(target) !== type ||
      !Array.isArray(packages) ||
      packages.length === 0
    ) {
      throw new InputError('Invalid Trivy dependency tree.');
    }
    targets.delete(target);
    if (records == null) continue;
    if (!Array.isArray(records)) throw new InputError('Expected Trivy advisories.');
    findings.push(...records.map((record) => finding(record)));
  }
  if (targets.size > 0) throw new InputError('Missing Trivy dependency tree.');
  return findings;
}
