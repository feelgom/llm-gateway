import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from 'node:fs';
import { dirname, join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import Ajv2020 from 'ajv/dist/2020.js';

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const contracts = join(root, 'contracts');
const readJson = (path) => JSON.parse(readFileSync(path, 'utf8'));
const selected = process.env.CASE || 'all';
const rejection = selected === 'reject-secret-and-invalid-runtime';
const { values } = parseArgs({ options: { evidence: { type: 'string' } } });
const evidence = values.evidence || join(process.env.E || join(root, '.omo/evidence/serverless-llm-gateway'), 'task-1');
mkdirSync(join(evidence, 'contracts'), { recursive: true });
const name = rejection ? 'rejections' : 'contracts';
const incomplete = `${JSON.stringify({ runtime: 'node', case: selected, passed: false, status: 'incomplete' })}\n`;
writeFileSync(join(evidence, `${name}.json`), incomplete);
writeFileSync(join(evidence, 'contracts', `node-${name}.json`), incomplete);
assert(['all', 'reject-secret-and-invalid-runtime'].includes(selected), 'Unknown CASE');
const fixtures = readJson(join(contracts, 'fixtures/cases.json'));
const ajv = new Ajv2020({ allErrors: true, strict: false, validateFormats: false });
const api = readJson(join(contracts, 'admin.openapi.yaml'));
for (const name of Object.keys(api.components.schemas)) {
  ajv.compile({ $ref: `#/components/schemas/${name}`, components: api.components });
}
const results = fixtures.filter((fixture) => !rejection || !fixture.accepted).map((fixture) => {
  const source = readJson(join(contracts, fixture.schema));
  const schema = fixture.definition
    ? { $ref: `#/components/schemas/${fixture.definition}`, components: source.components }
    : source;
  const validate = ajv.compile(schema);
  const payload = JSON.parse(JSON.stringify(fixture.payload));
  validate(payload);
  const errors = (validate.errors || []).map((error) => error.keyword).sort();
  if ('currentRevision' in fixture && payload.revision <= fixture.currentRevision) errors.push('staleRevision');
  const accepted = errors.length === 0;
  return { id: fixture.id, accepted, expected: fixture.accepted, passed: accepted === fixture.accepted, errors };
});
const passed = results.length > 0 && results.every((result) => result.passed);
const sha256 = Object.fromEntries(readdirSync(contracts, { recursive: true, withFileTypes: true })
  .filter((entry) => entry.isFile()).map((entry) => join(entry.parentPath, entry.name)).sort()
  .map((path) => [relative(root, path), createHash('sha256').update(readFileSync(path)).digest('hex')]));
sha256['qa/check_contracts.py'] = createHash('sha256').update(readFileSync(join(root, 'qa/check_contracts.py'))).digest('hex');
const report = { runtime: 'node', case: selected, passed, results, sha256 };
const pythonPath = join(evidence, 'contracts', `python-${name}.json`);
let combinedReport;
if (existsSync(pythonPath)) {
  const python = readJson(pythonPath);
  assert.deepEqual(python.sha256, sha256, 'Python evidence is stale');
  const verdicts = (rows) => rows.map(({ id, accepted, expected, passed }) => ({ id, accepted, expected, passed }));
  assert.deepEqual(verdicts(results), verdicts(python.results), 'Cross-language outcomes differ');
  combinedReport = { passed, crossLanguage: true, python: relative(evidence, pythonPath), node: `contracts/node-${name}.json`, results: verdicts(results), sha256 };
}
writeFileSync(join(evidence, 'contracts', `node-${name}.json`), `${JSON.stringify(report, null, 2)}\n`);
if (combinedReport) writeFileSync(join(evidence, `${name}.json`), `${JSON.stringify(combinedReport, null, 2)}\n`);
console.log(JSON.stringify({ runtime: 'node', passed, count: results.length }));
assert(passed, 'Contract fixture verdict mismatch');
