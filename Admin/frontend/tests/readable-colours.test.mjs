import assert from 'node:assert/strict';
import { globSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

const css = readFileSync(new URL('../src/index.css', import.meta.url), 'utf8').replace(/\r\n/g, '\n');
const source = fileURLToPath(new URL('../src/', import.meta.url));
const files = globSync('**/*.{css,ts,tsx}', { cwd: source }).map((name) => [name, readFileSync(source + name, 'utf8')]);
const value = (name) => css.match(new RegExp(`--${name}: (#[0-9a-f]{6});`))?.[1];
const light = (hex) => [1, 3, 5].map((at) => parseInt(hex.slice(at, at + 2), 16) / 255)
    .map((part) => (part <= 0.03928 ? part / 12.92 : ((part + 0.055) / 1.055) ** 2.4))
    .reduce((sum, part, at) => sum + part * [0.2126, 0.7152, 0.0722][at], 0);
const contrast = (a, b) => { const [low, high] = [light(a), light(b)].sort((x, y) => x - y); return (high + 0.05) / (low + 0.05); };

test('text colours can be read on a card and on the page background', () => {
    for (const name of ['text-primary', 'text-secondary', 'text-muted', 'text-green', 'text-orange', 'text-red', 'text-blue', 'text-teal']) {
        assert.ok(value(name), `--${name} is missing`);
        for (const back of ['bg-card', 'bg-main']) assert.ok(contrast(value(name), value(back)) >= 4.5, `--${name} on --${back}: ${contrast(value(name), value(back)).toFixed(2)}`);
    }
});

test('white text can be read on every filled button', () => {
    for (const name of ['btn-pause', 'btn-end-call', 'fill-green', 'fill-red', 'fill-blue']) {
        assert.ok(value(name), `--${name} is missing`);
        assert.ok(contrast('#ffffff', value(name)) >= 4.5, `white on --${name}: ${contrast('#ffffff', value(name)).toFixed(2)}`);
    }
});

test('an accent colour is never used for text', () => {
    const found = files.flatMap(([name, text]) => (text.match(/(?<![-\w])color: '?var\(--(accent|status)-[^)]*\)/g) ?? []).map((rule) => `${name}: ${rule}`));
    // The five small pictures on the System Health cards, each beside its own label.
    assert.deepEqual(found.filter((rule) => !/HealthOverviewCards\.tsx/.test(rule)), []);
});

test('every colour name that is used has a value', () => {
    const all = files.map(([, text]) => text).join('\n');
    const known = new Set([...all.matchAll(/(--[a-z0-9-]+)['"]?\s*:/g)].map((match) => match[1]));
    const used = new Set([...all.matchAll(/var\((--[a-z0-9-]+)/g)].map((match) => match[1]));
    assert.ok(used.size > 20);
    assert.deepEqual([...used].filter((name) => !known.has(name)), []);
});
