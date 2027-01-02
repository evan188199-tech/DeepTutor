import { createHash } from 'node:crypto';

// This preference cannot select a local executable or change the developer attach path.
export function connectionChoice(value) {
  if (value?.mode === 'local') return { mode: 'local' };
  const input = value?.url;
  if (value?.mode !== 'remote' || typeof input !== 'string'
    || !/^https:\/\/[^\s/?#@\\]+\/?$/i.test(input) || /[\x00-\x1f\x7f]/.test(input)) {
    throw new Error('Expected an HTTPS origin');
  }
  const url = new URL(input);
  if (!url.hostname || url.username || url.password || url.protocol !== 'https:') {
    throw new Error('Expected an HTTPS origin');
  }
  return { mode: 'remote', url: url.origin };
}

export function remotePartition(origin) {
  return 'persist:deeptutor-remote-' + createHash('sha256').update(origin).digest('hex');
}

export function sameServer(target, origin) {
  try {
    const url = new URL(target);
    return url.protocol === 'https:' && !url.username && !url.password && url.origin === origin;
  } catch { return false; }
}

// Install before loadURL. Remote content never gets a preload, local file menu
// or a second renderer with less restrictive navigation and permissions.
export function confineRemote(content, origin, isActive, onFailure, approveMedia) {
  const owns = (sender, source) => isActive() && sender === content
    && sameServer(content.getURL(), origin) && sameServer(source, origin);
  content.session.setPermissionCheckHandler((sender, permission, source) =>
    permission === 'clipboard-sanitized-write' && owns(sender, source));
  content.session.setPermissionRequestHandler(async (sender, permission, callback, details) => {
    const allowed = () => owns(sender, details.requestingUrl) && details.isMainFrame !== false;
    if (!allowed()) return callback(false);
    if (permission === 'clipboard-sanitized-write') return callback(true);
    if (permission !== 'media') return callback(false);
    const approved = await approveMedia().catch(() => false);
    callback(approved && allowed());
  });
  const restrict = (event, url) => {
    if (!sameServer(url, origin)) event.preventDefault();
  };
  content.on('will-navigate', restrict);
  content.on('will-redirect', restrict);
  content.on('will-attach-webview', event => event.preventDefault());
  content.setWindowOpenHandler(() => ({ action: 'deny' }));
  content.on('did-fail-load', (_event, code, _description, _url, mainFrame) => {
    if (mainFrame && code !== -3 && isActive()) onFailure();
  });
  content.on('did-navigate', (_event, _url, code) => {
    if (code >= 500 && isActive()) onFailure();
  });
  content.on('render-process-gone', () => { if (isActive()) onFailure(); });
}
