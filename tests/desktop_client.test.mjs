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

test('a pick is saved on the computer; sending carries the images, then forgets them', async () => {
  const calls = [];
  const c = new DesktopClient({ fetch: async (url, o) => { calls.push([o.method, url, JSON.parse(o.body)]); return ok(o.method === 'PUT' ? { model: 'opus', effort: 'high' } : { ok: true }); } });
  c.openId = 's'; c.session = { id: 's', model: 'claude-x', own_model: 'claude-x', effort: 'high' };
  assert.deepEqual(await c.saveSettings({ model: 'opus' }), { chat: { model: 'opus', effort: 'high' } });
  assert.deepEqual(calls[0], ['PUT', '/api/desktop/sessions/s/settings', { model: 'opus', effort: '' }]);
  assert.equal(c.chat().model, 'opus');
  const up = await c.upload(new Blob([new Uint8Array([1, 2, 3])], { type: 'image/png' }));
  await c.send('hey', { thread: 's', files: [up.id] });
  const body = calls[1][2];
  assert.deepEqual(body.images, [{ mime: 'image/png', data: 'AQID' }]);
  assert.ok(body.nonce); assert.equal(c.uploads.size, 0);
  await assert.rejects(c.send('x', {}), /选一个会话/);
});

test('a session opened again shows at once, then only the news is asked for', async () => {
  const base = { session: { id: 's', title: 'T', model: 'm', effort: 'high' }, queue: [], error: '', errors: 0, held: false, live: '' };
  const answers = [{ ...base, sig: '1', cursor: 0, reset: true, has_more: true, messages: [user, reply('par', 'streaming')] }];
  const asked = []; let idle;
  const c = new DesktopClient({ fetch: async (url) => { asked.push(url); if (answers.length) return ok(answers.shift()); idle(); return new Promise(() => {}); } });
  const open = async () => {
    const log = [], quiet = new Promise(r => { idle = r; });
    const sub = c.subscribe('s', { onSnapshot: (s) => log.push(['snap', s.messages.at(-1).content, s.inflight, s.has_more, asked.length]),
      onMessage: (m) => log.push(['msg', m.content]), onDone: (d) => log.push(['done', d.status]) });
    await quiet; sub.close();
    return log;
  };
  assert.deepEqual(await open(), [['snap', 'par', 2, true, 1]]);
  answers.push({ ...base, sig: '2', cursor: 0, messages: [user, reply('partial', 'done')] });
  assert.deepEqual(await open(), [['snap', 'par', 2, true, 2], ['msg', 'partial'], ['done', 'done']]);
  assert.match(asked[2], /start=0&sig=1$/);
});
