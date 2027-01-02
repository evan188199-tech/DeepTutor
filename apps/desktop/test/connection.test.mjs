import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';
import { connectionChoice, remotePartition, confineRemote } from '../src/connection.mjs';

const url = 'https://tutor.example:8443';
const remote = { mode: 'remote', url };

test('stores only the server origin and isolates its login', () => {
  assert.deepEqual(connectionChoice({ ...remote, url: url + '/', token: 'ignored' }), remote);
  assert.deepEqual(connectionChoice({ mode: 'local', url }), { mode: 'local' });
  for (const bad of ['http://127.0.0.1', 'http://192.168.0.1', 'file:///t', url + '/login',
    'https://name@host', url + '/?', url + '#', url + '?token=x', url + '/..', 'https://a\\b']) {
    assert.throws(() => connectionChoice({ ...remote, url: bad }));
  }
  assert.notEqual(remotePartition(url), remotePartition('https://tutor.example'));
  assert.notEqual(remotePartition(url), 'persist:deeptutor');
});

test('navigation, clipboard and media are confined to the active remote view', async () => {
  const page = new EventEmitter();
  let active = true;
  let failures = 0;
  page.getURL = () => url + '/login';
  page.setWindowOpenHandler = handler => { page.open = handler; };
  page.session = {
    setPermissionCheckHandler: handler => { page.check = handler; },
    setPermissionRequestHandler: handler => { page.request = handler; },
  };
  confineRemote(page, url, () => active, () => failures++, async () => true);
  assert.equal(page.open({ url }).action, 'deny');
  for (const event of ['will-navigate', 'will-redirect']) {
    for (const target of [url + '/login', 'https://tutor.example:8444', 'file:///a', 'about:blank']) {
      let blocked = false;
      page.emit(event, { preventDefault() { blocked = true; } }, target);
      assert.equal(blocked, target !== url + '/login');
    }
  }
  assert.equal(page.check(page, 'clipboard-sanitized-write', url), true);
  assert.equal(page.check({}, 'clipboard-sanitized-write', url), false);
  assert.equal(page.check(page, 'clipboard-sanitized-write', 'https://elsewhere.test'), false);
  const request = (permission, requestingUrl) => new Promise(resolve =>
    page.request(page, permission, resolve, { requestingUrl }));
  assert.equal(await request('media', url), true);
  assert.equal(await request('media', 'https://elsewhere.test'), false);
  assert.equal(await request('geolocation', url), false);
  page.emit('did-fail-load', {}, -3, '', url, true);
  page.emit('did-navigate', {}, url, 401);
  assert.equal(failures, 0);
  page.emit('did-fail-load', {}, -105, '', url, true);
  assert.equal(failures, 1);
  active = false;
  page.emit('render-process-gone');
  assert.equal(failures, 1);
  assert.equal(await request('media', url), false);
});

test('first launch chooses before boot, remembers the origin, retries, and returns to local', async () => {
  const main = await readFile(new URL('../src/main.mjs', import.meta.url), 'utf8');
  const flow = main.slice(main.indexOf('async function chooseConnection'), main.indexOf('function buildMenu()'));
  const state = {};
  const log = [];
  let saved;
  const api = runInNewContext(`
    let connection, active, interfaceWatcher, interfaceTimer;
    let busy = false, quitting = false, contentVisible = false;
    ${flow}
    ({ restoreConnection, connect, chooseConnection, startConnection });
  `, {
    connectionChoice, state, existsSync: () => false, watchInterface() {}, clearTimeout,
    t: key => key, connectionFile: 'connection', activeFile: 'active', interfaceFile: 'interface',
    status: next => Object.assign(state, next), buildMenu() {},
    readJSON: async name => name === 'connection' ? saved : null,
    writeJSON: async (_file, value) => { saved = value; },
    stopWorker: async () => {}, boot: () => log.push('local'),
    openContent: async ready => {
      log.push(ready.url);
      if (log.length === 1) throw Error('offline');
      Object.assign(state, ready);
    },
  });
  await api.restoreConnection();
  assert.equal(state.phase, 'choose');
  await api.connect({ ...remote, url: 'http://test' });
  assert.equal(state.phase, 'choose');
  assert.equal(saved, undefined);
  await api.connect(remote);
  assert.equal(state.phase, 'error');
  assert.deepEqual(saved, remote);
  await api.startConnection();
  assert.equal(state.owned, false);
  await api.restoreConnection();
  await api.chooseConnection();
  await api.connect({mode: 'local'});
  assert.deepEqual(log, [url, url, url, 'local']);
  assert.equal(saved.mode, 'local');
  assert.equal(state.url, null);
});
