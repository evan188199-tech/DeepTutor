import assert from 'node:assert/strict';
import { app, session } from 'electron';
import { existsSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { remotePartition } from '../../src/connection.mjs';

const home = process.env.OPEN_DEEPTUTOR_TEST_HOME;
app.setPath('userData', home);
const url = 'https://study.example';
const created = new Promise(resolve => app.once('browser-window-created', (_, win) => resolve(win)));

async function waitFor(condition) {
  for (let i = 0; i < 200; i++) {
    if (await condition()) return;
    await delay(40);
  }
  assert.fail('Timed out waiting for desktop state');
}

async function verify() {
  await app.whenReady();
  let online = false;
  const remote = session.fromPartition(remotePartition(url));
  remote.protocol.handle('https', () => new Response(online ? '<h1>Server login</h1>' : 'offline', {
    status: online ? 200 : 503, headers: { 'content-type': 'text/html' },
  }));
  await import('../../src/main.mjs');
  const window = await created;
  const run = source => window.webContents.executeJavaScript(source);
  const phase = value => waitFor(() => run("document.documentElement.dataset.phase === '" + value + "'"));
  await phase('choose');
  await run("document.getElementById('server').value = 'https://study.example'; document.getElementById('connect').click()");
  await phase('error');
  online = true;
  await run("document.getElementById('retry').click()");
  await phase('ready');
  const page = window.contentView.children[0].webContents;
  assert.equal(page.session, remote);
  assert.equal(await page.executeJavaScript('document.querySelector("h1").textContent'), 'Server login');
  assert.equal(await page.executeJavaScript('typeof window.desktop + typeof require'), 'undefinedundefined');
  assert.deepEqual(JSON.parse(await readFile(join(home, 'connection.json'), 'utf8')), { mode: 'remote', url });
  for (const name of ['active.json', 'workspace', 'upgrade.json']) assert.equal(existsSync(join(home, name)), false);
}
verify().then(() => app.exit(0), error => { console.error(error); app.exit(1); });
