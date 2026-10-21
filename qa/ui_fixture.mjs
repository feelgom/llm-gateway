import { createServer } from 'node:http';
import { createHash, randomBytes } from 'node:crypto';
import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { resolve, extname } from 'node:path';

const root = resolve(import.meta.dirname, '..');
const configPath = process.argv[2];
if (!configPath) throw new Error('A private runtime config path is required');
const codes = new Map();
const tokens = new Map();
const requests = [];
let mode = 'happy';
let base;
const organizations = [
  { orgId: 'org-alpha', name: '테스트 연구 조직', enabled: true, version: 1 },
  { orgId: 'org-beta', name: '테스트 개발 조직', enabled: true, version: 1 },
];
const server = createServer(async (req, res) => {
  const url = new URL(req.url, base);
  res.setHeader('cache-control', 'no-store');
  const json = (status, value) => { res.writeHead(status, { 'content-type': 'application/json' }).end(JSON.stringify(value)); };
  const body = async () => {
    const chunks = []; let length = 0;
    for await (const chunk of req) { length += chunk.length; if (length > 4096) throw new Error('Fixture body too large'); chunks.push(chunk); }
    return Buffer.concat(chunks).toString();
  };
  try {
    if (url.pathname === '/__fixture/mode' && req.method === 'POST') {
      if (req.headers.origin && req.headers.origin !== base) { json(403, {}); return; }
      const value = JSON.parse(await body());
      if (!['happy', 'empty', 'forbidden', 'server-error', 'expired', 'short-session', 'slow', 'member'].includes(value.mode)) { json(400, {}); return; }
      mode = value.mode; json(200, { fixture: true }); return;
    }
    if (url.pathname === '/__fixture/requests') { json(200, { fixture: true, requests }); return; }
    if (url.pathname === '/config.json') {
      json(200, { apiBaseUrl: base, gatewayUrl: base, cognitoDomain: base, clientId: 'local-identity-fixture', redirectUri: `${base}/callback` }); return;
    }
    if (url.pathname === '/oauth2/authorize') {
      if (url.searchParams.get('redirect_uri') !== `${base}/callback` || url.searchParams.get('code_challenge_method') !== 'S256') { json(400, {}); return; }
      const code = randomBytes(24).toString('base64url');
      codes.set(code, url.searchParams.get('code_challenge'));
      const callback = new URL('/callback', base);
      callback.search = new URLSearchParams({ code, state: url.searchParams.get('state') ?? '' }).toString();
      res.writeHead(302, { location: callback.href }).end(); return;
    }
    if (url.pathname === '/oauth2/token' && req.method === 'POST') {
      const values = new URLSearchParams(await body());
      const code = values.get('code');
      const expected = codes.get(code); codes.delete(code);
      if (!expected || createHash('sha256').update(values.get('code_verifier') ?? '').digest('base64url') !== expected || values.get('redirect_uri') !== `${base}/callback`) { json(400, {}); return; }
      const access = randomBytes(32).toString('base64url');
      const expires = mode === 'short-session' ? 3 : 900;
      tokens.set(access, Date.now() + expires * 1000);
      json(200, { access_token: access, token_type: 'Bearer', expires_in: expires }); return;
    }
    if (url.pathname === '/logout') { res.writeHead(302, { location: base }).end(); return; }
    if (url.pathname.startsWith('/admin/')) {
      const expiry = tokens.get(req.headers.authorization?.replace(/^Bearer /, '')) ?? 0;
      let status = expiry <= Date.now() || mode === 'expired' ? 401 : mode === 'forbidden' ? 403 : mode === 'server-error' ? 500 : 200;
      requests.push({ method: req.method, path: url.pathname, status, bearerPresent: Boolean(req.headers.authorization?.startsWith('Bearer ')), fixture: true });
      if (mode === 'slow') await new Promise((done) => setTimeout(done, 1000));
      if (status !== 200) { json(status, { error: { code: 'fixture_error', message: 'safe local error' } }); return; }
      if (url.pathname === '/admin/me') {
        json(200, { userSub: 'synthetic-user', memberships: mode === 'empty' ? [] : organizations.map((org) => ({
          orgId: org.orgId, userSub: 'synthetic-user', role: mode === 'member' ? 'member' : 'owner', enabled: true, version: 1,
          teamMemberships: [{ teamId: `${org.orgId}-team`, isAdmin: false, enabled: true, version: 1 }],
        })) }); return;
      }
      if (url.pathname === '/admin/organizations') { json(200, { items: mode === 'empty' ? [] : organizations, nextCursor: null }); return; }
      const org = organizations.find((item) => url.pathname === `/admin/organizations/${item.orgId}/teams`);
      if (org) { json(200, { items: [{ orgId: org.orgId, teamId: `${org.orgId}-team`, name: org.orgId === 'org-alpha' ? '테스트 연구 팀' : '테스트 개발 팀', enabled: true, version: 1 }], nextCursor: null }); return; }
      json(404, {}); return;
    }
    const requested = resolve(root, 'web/dist', `.${decodeURIComponent(url.pathname)}`);
    if (requested !== resolve(root, 'web/dist') && !requested.startsWith(`${resolve(root, 'web/dist')}/`)) { json(404, {}); return; }
    const file = extname(requested) ? requested : resolve(root, 'web/dist/index.html');
    const data = await readFile(file);
    const types = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' };
    res.writeHead(200, { 'content-type': types[extname(file)] ?? 'application/octet-stream' }).end(data);
  } catch (error) {
    if (!(error instanceof Error)) throw error;
    json(500, { error: 'local_fixture_failure' });
  }
});
server.listen(0, '127.0.0.1', async () => {
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('Fixture requires TCP');
  base = `http://127.0.0.1:${address.port}`;
  await mkdir(resolve(configPath, '..'), { recursive: true });
  await writeFile(configPath, JSON.stringify({ fixture: ['local-identity', 'local-admin-api'], uiUrl: base,
    pid: process.pid, port: address.port, startedAt: new Date().toISOString() }), { mode: 0o600 });
});
process.on('SIGTERM', () => { server.closeAllConnections(); server.close(); });
