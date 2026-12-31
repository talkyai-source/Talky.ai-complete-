// Fraud rules are checked on calls: the Safety page offers only what the server applies.
import assert from 'node:assert/strict';
import test from 'node:test';
import { response, state, text } from './bh-harness.mjs';
import { confirm, dialog, draw, field, press, refusal, type, writes } from './ops-harness.mjs';

const base = { id: '40000000-0000-4000-8000-000000000001', tenant_id: null, rule_name: 'Too many calls', rule_type: 'velocity_spike',
    parameters: {}, warn_threshold: 4, block_threshold: 8, action_on_trigger: 'block', analysis_window_minutes: 60,
    is_active: true, priority: 10, created_at: '2026-12-01T00:00:00+00:00', updated_at: '2026-12-01T00:00:00+00:00' };
const old = { ...base, id: '40000000-0000-4000-8000-000000000002', rule_name: 'Night', rule_type: 'after_hours', action_on_trigger: 'suspend' };
const open = async (rules, write) => {
    await draw('SafetyPage', (request, url) => {
        if (request.method !== 'GET') return write?.(request) ?? response(base);
        if (url.pathname === '/admin/abuse/rules') return response(rules);
        if (url.pathname === '/admin/abuse/events') return response([]);
    });
};
const options = (label) => [...field(label).options].map((node) => [node.value, node.textContent]);
const save = () => [...state.host.querySelectorAll('button')].find((node) => node.textContent.trim() === 'Save rule');

test('the banner says rules are checked; only checked types and actions are offered, in words', async () => {
    await open([base]);
    assert.match(text(), /Rules are checked before each outbound call\./);
    assert.doesNotMatch(text(), /only saved for now|no call is checked/);
    assert.match(text(), /Many calls in a short time/);
    assert.match(text(), /Stop calls while it lasts/);
    await press('New rule');
    assert.deepEqual(options('Checks for'), [
        ['velocity_spike', 'Many calls in a short time'], ['repeat_number', 'Same number again and again'],
        ['sequential_dialing', 'Numbers in a row'], ['toll_fraud', 'Calls to high-risk countries'],
        ['international_spike', 'Many different countries'], ['short_duration_pattern', 'Many very short calls'],
        ['wangiri', 'Very short calls to the same number']]);
    assert.deepEqual(options('When found'), [['flag', 'Only record it'], ['warn', 'Record it as a warning'],
        ['throttle', 'Slow down: calls wait'], ['block', 'Stop calls while it lasts']]);
    assert.match(text(), /Counts the calls started\./);
    await type(field('Checks for'), 'short_duration_pattern');
    assert.match(text(), /under 10 seconds/);
});

test('thresholds: hidden, required and ordered by the action; the look back is bounded', async () => {
    await open([]);
    await press('New rule');
    await type(field('Rule name'), 'Run');
    assert.equal(field('Stop at'), undefined);
    assert.equal(save().disabled, true);
    await type(field('Warn at'), '3');
    assert.equal(save().disabled, false);
    await type(field('When found'), 'throttle');
    assert.match(text(), /Stop at 5 means five go through and the next one is stopped\./);
    assert.equal(save().disabled, true);
    assert.match(text(), /Enter the number to stop at\./);
    await type(field('Stop at'), '2');
    assert.match(text(), /Warn at cannot be above Stop at\./);
    assert.equal(save().disabled, true);
    await type(field('Stop at'), '5');
    assert.equal(save().disabled, false);
    for (const bad of ['0', '1.5']) {
        await type(field('Stop at'), bad);
        assert.equal(save().disabled, true, bad);
    }
    await type(field('Stop at'), '5');
    await type(field('Look back'), '1441');
    assert.equal(save().disabled, true);
    await type(field('Look back'), '1440');
    await type(field('When found'), 'flag');
    await press('Save rule');
    await confirm('Save rule');
    assert.deepEqual(writes().map((r) => [r.body.action_on_trigger, r.body.warn_threshold, r.body.block_threshold,
        r.body.analysis_window_minutes]), [['flag', 3, null, 1440]]);
});

test('an old rule is shown in words, can be switched off, and says why it cannot be saved', async () => {
    await open([old]);
    assert.match(text(), /After hours \(not checked\)/);
    assert.match(text(), /Suspend \(not checked\)/);
    await press('Edit');
    assert.match(text(), /Use calling hours in the call limits\./);
    assert.match(text(), /Automatic suspension is not available\./);
    assert.equal(save().disabled, true);
    await press('Turn off');
    await confirm('Turn off');
    assert.deepEqual([writes()[0].method, writes()[0].body.rule_type, writes()[0].body.is_active], ['PUT', 'after_hours', false]);
});

test("the server's refusal is shown in its own words", async () => {
    await open([{ ...base, is_active: false }], () => refusal('Set a block threshold for this action', 400));
    await press('Turn on');
    await confirm('Turn on');
    assert.match(dialog().textContent, /Set a block threshold for this action/);
});
