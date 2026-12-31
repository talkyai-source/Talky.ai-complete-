import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');
const [everyPage] = JSON.parse(read('vercel.json')).headers;
const header = (key) => everyPage.headers.find((entry) => entry.key === key)?.value;
const policy = Object.fromEntries(header('Content-Security-Policy').split(';').map((part) => {
  const [name, ...sources] = part.trim().split(/\s+/);
  return [name, sources];
}));

test('every page of the panel carries the protective headers', () => {
  assert.equal(everyPage.source, '/(.*)');
  assert.equal(header('X-Frame-Options'), 'DENY');
  assert.equal(header('X-Content-Type-Options'), 'nosniff');
  assert.equal(header('Referrer-Policy'), 'strict-origin-when-cross-origin');
  assert.deepEqual(policy['frame-ancestors'], ["'none'"]);
  assert.deepEqual(policy['object-src'], ["'none'"]);
  assert.deepEqual(policy['base-uri'], ["'none'"]);
});

test('scripts run only from the panel and the robot check, never inline', () => {
  const robotCheck = new URL(read('src/components/TurnstileWidget.tsx').match(/https:\/\/[^'"`]+api\.js/)[0]).origin;
  assert.deepEqual(policy['script-src'], ["'self'", robotCheck]);
  assert.deepEqual(policy['frame-src'], [robotCheck]);
  assert.equal(/<script(?![^>]*\bsrc=)[^>]*>/.test(read('index.html')), false);
});

test('recordings, downloads and the sign-in picture still load', () => {
  assert.ok(policy['media-src'].includes('blob:'));
  assert.ok(policy['img-src'].includes('data:') && policy['img-src'].includes('blob:'));
  assert.ok(policy['connect-src'].includes("'self'"));
});
