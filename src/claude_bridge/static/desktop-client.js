// The Claude desktop app's sessions behind the interface the chat widget already speaks (bridge-client.js): threads are
// the app's sessions, messages come from their transcripts, sending continues the session itself. The server only
// relays (/api/desktop/*); updates arrive by long polling, a few times a second while a reply is being written.
import { BridgeClient, BridgeAuthError } from './bridge-client.js';

export const RECENT = 'recent', SCHEDULED = 'scheduled';
const RECENT_COUNT = 25;
const KEEP_SESSIONS = 10, LIST_FRESH = 30000;
const EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max'];

// "claude-opus-5-5[1m]" → "Opus 5.5 (1M)"
export function modelName(id) {
  const m = /^claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?(\[1m\])?$/.exec(id || '');
  return m ? `${m[1][0].toUpperCase()}${m[1].slice(1)} ${m[2]}${m[3] ? `.${m[3]}` : ''}${m[4] ? ' (1M)' : ''}` : (id || '');
}

const toBase64 = async (blob) => {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  let s = '';
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
};

export class DesktopClient extends BridgeClient {
  // onSession(session): the open session's own model / effort became known; onNotice(text): something to tell the user
  constructor({ store = null, onSession = null, onNotice = null, ...opts } = {}) {
    super({ baseUrl: '/api', ...opts });
    this.store = store || { get: (k, d) => d, set() {} };
    this.onSession = onSession; this.onNotice = onNotice;
    this.items = []; this.rev = ''; this.session = null; this.openId = null;
    this.uploads = new Map(); this.seq = 0; this.listAt = 0;
    this.kept = new Map();   // id → where its last subscription left off: opened again, it shows at once and only the news is fetched
  }
  url(id, rest = '') { return `/desktop/sessions/${encodeURIComponent(id)}${rest}`; }

  // ---- the list ----
  // → did it change?
  async refresh() {
    const d = await this.request('GET', `/desktop/sessions?rev=${encodeURIComponent(this.rev)}`);
    this.listAt = Date.now();
    if (d.same) return false;
    this.items = d.items; this.rev = d.rev;
    return true;
  }
  // the list is recent enough to show without asking again first
  get fresh() { return !!this.rev && Date.now() - this.listAt < LIST_FRESH; }
  inNode(node) {
    if (node === SCHEDULED) return this.items.filter(i => i.scheduled);
    const own = this.items.filter(i => !i.scheduled);
    return node === RECENT ? own.slice(0, RECENT_COUNT) : own.filter(i => `p:${i.project}` === node);
  }
  projects() {
    const by = new Map();
    for (const i of this.items) if (!i.scheduled) { const p = by.get(i.project) || { name: i.project, n: 0, busy: 0 }; p.n++; p.busy += i.busy ? 1 : 0; by.set(i.project, p); }
    return [...by.values()];
  }
  async threads(node) {
    if (!this.rev) await this.refresh();
    const items = this.inNode(node), last = this.store.get(`bridge_desktop_open_${node}`, '');
    return { items, current: items.some(i => i.id === last) ? last : null, scope: node };
  }
  async selectThread(id, node) { this.store.set(`bridge_desktop_open_${node}`, id); return { thread: id }; }

  // ---- one session ----
  messages(id, { before = 0 } = {}) { return this.request('GET', this.url(id, `/messages?before=${before}`)); }
  fileUrl(id) { const [sid, offset, i] = String(id).split('/'); return `${this.baseUrl}${this.url(sid, `/files/${offset}/${i}`)}`; }
  // images stay on this page until the message is sent
  async upload(blob, { name = '' } = {}) {
    const id = `up-${++this.seq}`;
    this.uploads.set(id, { mime: blob.type || 'image/png', data: await toBase64(blob) });
    return { id, name };
  }
  async send(text, { thread = null, files = [] } = {}) {
    if (!thread) throw new Error('先在左边选一个会话');
    const images = files.map(f => this.uploads.get(f)).filter(Boolean);
    // the same message again after a send that never answered keeps its number: the computer takes it only once
    const key = JSON.stringify([thread, text, files]);
    if (this.unsent?.key !== key) this.unsent = { key, nonce: `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}` };
    const { nonce } = this.unsent;
    await this.request('POST', this.url(thread, '/messages'), { text, images, nonce });
    if (this.unsent?.key === key) this.unsent = null;
    for (const f of files) this.uploads.delete(f);
    return { thread };
  }
  cancel() { return this.request('POST', this.url(this.openId, '/stop')); }
  removeQueued(id, item) { return this.request('DELETE', this.url(id, `/queue/${item}`)); }
  sendQueueNow(id) { return this.request('POST', this.url(id, '/queue/send-now')); }

  // ---- model / effort: the session's own unless picked here (the computer remembers the pick, per session) ----
  chat() {
    const s = this.session?.id === this.openId ? this.session : null;
    return { model: s?.model || '', effort: s?.effort || '' };
  }
  async settings() {
    const base = await super.settings(''), chat = this.chat(), own = this.session?.own_model;
    const models = (base.models || []).filter(m => m.id);
    for (const id of [own, chat.model]) if (id && !models.some(m => m.id === id)) models.unshift({ id, label: modelName(id), group: '这个会话' });
    return { ...base, chat, models, efforts: EFFORTS, agent: { online: true },
      uploads: { enabled: true, max_bytes: 5 * 1024 * 1024, max_files: 10 } };
  }
  async saveSettings(patch) {
    const id = this.openId;
    if (!id) throw new Error('先在左边选一个会话');
    const d = await this.request('PUT', this.url(id, '/settings'), { model: patch.model || '', effort: patch.effort || '' });
    if (this.session?.id === id) this.session = { ...this.session, ...d };
    const kept = this.kept.get(id);
    if (kept) kept.session = { ...kept.session, ...d };
    return { chat: this.chat() };
  }
  subscribe(id, handlers = {}) { this.openId = id; return new DesktopSubscription(this, id, handlers); }
}

const live = (m) => m?.status === 'streaming' || m?.status === 'pending';

export class DesktopSubscription {
  constructor(client, id, handlers, { retry = 2000 } = {}) {
    this.client = client; this.id = id; this.h = handlers; this.retry = retry;
    this.shown = new Map();   // id → the message as last handed to the page
    this.tail = [];           // the server's newest messages, from `cursor` on
    this.cursor = -1; this.sig = ''; this.errors = null; this.queue = ''; this.inflight = null;
    this.closed = false; this.fallback = false; this.at = 0; this.abort = null; this.nap = null; this.more = false;
    const kept = client.kept.get(id);
    if (kept) queueMicrotask(() => { if (!this.closed) this._resume(kept); this._loop(); });
    else this._loop();
  }

  // opened before on this page: show what it had, then ask only for what came since
  _resume(k) {
    Object.assign(this, { shown: new Map(k.shown), tail: k.tail, cursor: k.cursor, sig: k.sig, queue: k.queue, inflight: k.inflight, errors: k.errors, more: k.more });
    this.h.onSnapshot?.({ thread: { id: this.id, title: k.session?.title || '' }, messages: [...this.shown.values()].map(m => JSON.parse(m)),
      inflight: k.inflight, queue: JSON.parse(k.queue || '[]'), has_more: k.more, agent: { online: true }, jobs: [] });
    this._session(k.session);
  }
  _keep() {
    const { shown, tail, cursor, sig, queue, inflight, errors, more } = this, kept = this.client.kept;
    kept.delete(this.id);
    kept.set(this.id, { shown, tail, cursor, sig, queue, inflight, errors, more, session: this.client.session });
    if (kept.size > KEEP_SESSIONS) kept.delete(kept.keys().next().value);
  }
  _session(s) {
    if (!s) return;
    const known = this.client.session;
    this.client.session = s;
    if (known?.id !== s.id || known.model !== s.model || known.effort !== s.effort) this.client.onSession?.(s);
  }

  async _loop() {
    let wait = this.retry;
    while (!this.closed) {
      if (globalThis.document?.hidden) { await this._sleep(3600e3); continue; }  // wake() ends it
      let timer = null;
      try {
        this.abort = new AbortController();
        timer = setTimeout(() => this.abort?.abort(), 50000);
        const r = await this._watch(this.abort.signal);
        if (this.closed) return;
        this.at = Date.now(); wait = this.retry;
        if (this.fallback) { this.fallback = false; this.h.onFallback?.(false); }
        this._apply(r);
      } catch (err) {
        if (this.closed) return;
        if (err instanceof BridgeAuthError) { this.close(); return; }
        if (err.status === 404) { this.close(); this.client.kept.delete(this.id); this.client.onNotice?.(err.message); return; }
        if (!this.fallback) { this.fallback = true; this.h.onFallback?.(true); }
        await this._sleep(wait);
        wait = Math.min(wait * 2, 15000);
      } finally { clearTimeout(timer); }
    }
  }
  async _watch(signal) {
    const c = this.client, q = new URLSearchParams({ start: String(this.cursor), sig: this.sig });
    const res = await c.fetch(`${c.baseUrl}${c.url(this.id, `/watch?${q}`)}`, { signal });
    if (res.status === 401) { c.onAuthLost?.(); throw new BridgeAuthError('未登录'); }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw Object.assign(new Error(data.detail || `HTTP ${res.status}`), { status: res.status });
    return data;
  }

  _apply(r) {
    const fresh = this.cursor < 0 || !!r.reset;
    if (r.messages) {
      if (!fresh) {
        // the conversation was rewound: what is on the page past this point is gone → open it again
        const from = r.messages[0]?.id ?? Infinity, ids = new Set(r.messages.map(m => m.id));
        if ([...this.shown.keys()].some(id => id >= from && !ids.has(id))) { this.cursor = -1; this.sig = ''; this.client.kept.delete(this.id); return; }
      }
      this.tail = r.messages; this.cursor = r.cursor;
    }
    this.sig = r.sig;
    const last = this.tail[this.tail.length - 1];
    const msgs = this.tail.map(m => m === last && r.live && live(m) ? { ...m, content: m.content + r.live } : m);
    const inflight = live(last) ? last.id : null, was = this.inflight;
    this.inflight = inflight;
    const s = r.session;
    if (fresh) {
      this.more = !!r.has_more;
      this.shown = new Map(msgs.map(m => [m.id, JSON.stringify(m)]));
      this.queue = JSON.stringify(r.queue || []);
      this.h.onSnapshot?.({ thread: { id: this.id, title: s?.title || '' }, messages: msgs, inflight, queue: r.queue || [],
        has_more: this.more, agent: { online: true }, jobs: [] });
    } else {
      for (const m of msgs) {
        const raw = JSON.stringify(m);
        if (this.shown.get(m.id) === raw) continue;
        this.shown.set(m.id, raw);
        this.h.onMessage?.({ ...m });
      }
      if (was != null && inflight == null) this.h.onDone?.({ message_id: was, status: msgs.find(m => m.id === was)?.status || 'done' });
      const q = JSON.stringify(r.queue || []);
      if (q !== this.queue) { this.queue = q; this.h.onQueue?.({ thread: this.id, items: r.queue || [] }); }
    }
    if (r.error && (this.errors === null ? r.held : r.errors > this.errors)) this.client.onNotice?.(r.error);
    this.errors = r.errors || 0;
    this._session(s);
    this._keep();
  }

  _sleep(ms) { return new Promise((resolve) => { const t = setTimeout(resolve, ms); this.nap = () => { clearTimeout(t); resolve(); }; }).finally(() => { this.nap = null; }); }
  // the page is visible again: a request that was frozen in the background is dropped, a pause ends
  wake() { if (this.closed) return; if (this.nap) this.nap(); else if (Date.now() - this.at > 25000) this.abort?.abort(); }
  close() { this.closed = true; this.abort?.abort(); this.nap?.(); }
}
