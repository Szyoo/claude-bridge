import test from 'node:test';
import assert from 'node:assert/strict';
import { DesktopClient, modelName, RECENT, SCHEDULED } from '../src/claude_bridge/static/desktop-client.js';

const ok = (d) => ({ ok: true, status: 200, json: async () => d });
const user = { id: 1, role: 'user', content: 'hi', events: [] };
const reply = (content, status) => ({ id: 2, role: 'assistant', content, status, events: [] });

test('model names', () => {
  assert.equal(modelName('claude-opus-5-5'), 'Opus 5.5');
  assert.equal(modelName('claude-fable-5'), 'Fable 5');
  assert.equal(modelName('claude-sonnet-5-6[1m]'), 'Sonnet 5.6 (1M)');
  assert.equal(modelName('other'), 'other');
});

test('sessions are grouped by project, scheduled ones apart', async () => {
  const c = new DesktopClient({ fetch: async () => ok({ rev: 'a', items: [{ id: '1', project: 'x' }, { id: '2', project: 'y', busy: true }, { id: '3', project: 'x', scheduled: true }] }) });
  await c.refresh();
  assert.deepEqual(c.inNode(RECENT).map(i => i.id), ['1', '2']);
  assert.deepEqual(c.inNode('p:x').map(i => i.id), ['1']);
  assert.deepEqual(c.inNode(SCHEDULED).map(i => i.id), ['3']);
  assert.deepEqual(c.projects(), [{ name: 'x', n: 1, busy: 0 }, { name: 'y', n: 1, busy: 1 }]);
});

test('a session is followed: snapshot, live text, end, rewind', async () => {
  const session = { id: 's', title: 'T', model: 'claude-x', effort: 'high' };
  const base = { session, queue: [], error: '', errors: 0, held: false, live: '' };
  const steps = [
    { ...base, sig: '1', cursor: 0, reset: true, has_more: true, messages: [user, reply('', 'streaming')] },
    { ...base, sig: '2', live: 'par' },
    { ...base, sig: '3', cursor: 0, messages: [user, reply('partial', 'done')] },
    { ...base, sig: '4', cursor: 0, messages: [user] },
    { ...base, sig: '5', cursor: 0, reset: true, messages: [user] },
  ];
  const log = [], asked = []; let done;
  const finished = new Promise(r => { done = r; });
  const c = new DesktopClient({ fetch: async (url) => {
    asked.push(url);
    if (!steps.length) { done(); return new Promise(() => {}); }
    return ok(steps.shift());
  } });
  const sub = c.subscribe('s', {
    onSnapshot: (s) => log.push(['snap', s.messages.length, s.inflight, s.has_more]),
    onMessage: (m) => log.push(['msg', m.id, m.content]),
    onDone: (d) => log.push(['done', d.message_id, d.status]),
  });
  await finished; sub.close();
  assert.deepEqual(log, [['snap', 2, 2, true], ['msg', 2, 'par'], ['msg', 2, 'partial'], ['done', 2, 'done'], ['snap', 1, null, false]]);
  assert.match(asked[1], /start=0&sig=1$/);
  assert.match(asked[4], /start=-1&sig=$/);
  assert.equal(c.chat().model, 'claude-x');
});

test('the same message sent again after a failure keeps its nonce; a new one after success', async () => {
  const seen = []; let fail = true;
  const c = new DesktopClient({ fetch: async (url, o) => { seen.push(JSON.parse(o.body).nonce); if (fail) throw new Error('offline'); return ok({ ok: true }); } });
  await assert.rejects(c.send('hey', { thread: 's' }));
  fail = false;
  await c.send('hey', { thread: 's' }); await c.send('hey', { thread: 's' });
  assert.equal(seen[0], seen[1]); assert.notEqual(seen[1], seen[2]);
});

test('sending carries the picked model and the images, then forgets them', async () => {
  let body;
  const c = new DesktopClient({ fetch: async (url, o) => { body = JSON.parse(o.body); return ok({ ok: true }); } });
  c.openId = 's'; await c.saveSettings({ model: 'claude-y' });
  const up = await c.upload(new Blob([new Uint8Array([1, 2, 3])], { type: 'image/png' }));
  await c.send('hey', { thread: 's', files: [up.id] });
  assert.equal(body.model, 'claude-y'); assert.deepEqual(body.images, [{ mime: 'image/png', data: 'AQID' }]);
  assert.ok(body.nonce); assert.equal(c.uploads.size, 0);
  await assert.rejects(c.send('x', {}), /选一个会话/);
});
