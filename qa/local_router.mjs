// Local Lambda adapter. Only the external MicroVM destination is synthetic.
import assert from 'node:assert/strict';
import { createServer, request as httpRequest } from 'node:http';
import { createHash, randomBytes } from 'node:crypto';
import { createRequire } from 'node:module';
import { once } from 'node:events';
import { readFile, writeFile } from 'node:fs/promises';
import { extname, resolve } from 'node:path';
import { Writable } from 'node:stream';
import { pathToFileURL } from 'node:url';

const require = createRequire(new URL('../router/package.json', import.meta.url));
const { DynamoDBClient } = require('@aws-sdk/client-dynamodb');
const { DynamoDBDocumentClient } = require('@aws-sdk/lib-dynamodb');
let smokeStatus;
globalThis.awslambda = {
  streamifyResponse: (callback) => callback,
  HttpResponseStream: { from(output, metadata) { smokeStatus = metadata.statusCode; return output; } },
};
const { handler } = await import('../router/dist/handler.mjs');
const { route, Pool, Intake, transport } = await import(pathToFileURL(process.env.LOCAL_ROUTER_EXPORTS));
assert.match(process.version, /^v24\./);
let smokeBody = '';
await handler({ headers: {}, rawPath: '/v1/models', requestContext: { http: { method: 'GET' } } },
  new Writable({ write(chunk, _encoding, done) { smokeBody += chunk; done(); } }));
assert.equal(smokeStatus, 401);
assert.equal(JSON.parse(smokeBody).error.code, 'invalid_api_key');
const client = new DynamoDBClient({ region: 'ap-northeast-1', maxAttempts: 3 });
const db = DynamoDBDocumentClient.from(client);
const now = () => Math.floor(Date.now() / 1000);
const pool = new Pool(db, {
  poolTable: process.env.POOL_TABLE, controlTable: process.env.CONTROL_TABLE,
  ledgerTable: process.env.LEDGER_TABLE, region: 'ap-northeast-1',
  imageIdentifier: 'synthetic', imageVersion: '1', executionRoleArn: 'synthetic',
}, {
  now,
  inspect: async (microvmId) => ({ microvmId, state: 'RUNNING' }),
  destination: async () => ({ endpoint: new URL(process.env.LOCAL_RUNTIME_URL), token: 'synthetic-jwe' }),
  run: async () => { throw new Error('local fixture only provisions one owned runtime'); },
});
const codes = new Map();
let base;
const server = createServer((request, response) => {
  void (async () => {
    const buffers = [];
    for await (const chunk of request) buffers.push(chunk);
    const body = Buffer.concat(buffers).toString();
    const url = new URL(request.url, base);
    const json = (status, value) => response.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store' }).end(JSON.stringify(value));
    if (url.pathname === '/__fixture/projection') {
      json(200, JSON.parse(await readFile(process.env.LOCAL_CHAIN_PROJECTION, 'utf8'))); return;
    }
    if (url.pathname === '/__fixture/control') {
      if (!process.env.LOCAL_CONTROL_URL || (request.headers.origin && request.headers.origin !== base)) { json(403, {}); return; }
      const proxy = httpRequest(new URL(request.url, process.env.LOCAL_CONTROL_URL), { method: request.method, headers: request.headers }, (upstream) => {
        response.writeHead(upstream.statusCode, upstream.headers); upstream.pipe(response);
      });
      proxy.on('error', () => response.destroy()); proxy.end(body); return;
    }
    if (url.pathname === '/config.json') {
      json(200, { apiBaseUrl: base, gatewayUrl: base, cognitoDomain: base, clientId: 'synthetic', redirectUri: `${base}/callback` }); return;
    }
    if (url.pathname === '/oauth2/authorize') {
      if (url.searchParams.get('redirect_uri') !== `${base}/callback` || url.searchParams.get('code_challenge_method') !== 'S256') { json(400, {}); return; }
      const code = randomBytes(24).toString('base64url');
      codes.set(code, url.searchParams.get('code_challenge'));
      response.writeHead(302, { location: `${base}/callback?${new URLSearchParams({ code, state: url.searchParams.get('state') ?? '' })}` }).end(); return;
    }
    if (url.pathname === '/oauth2/token') {
      const values = new URLSearchParams(body);
      const challenge = codes.get(values.get('code')); codes.delete(values.get('code'));
      if (!challenge || createHash('sha256').update(values.get('code_verifier') ?? '').digest('base64url') !== challenge || values.get('redirect_uri') !== `${base}/callback`) { json(400, {}); return; }
      json(200, { access_token: process.env.LOCAL_AUTH_TOKEN, token_type: 'Bearer', expires_in: 1800 }); return;
    }
    if (url.pathname === '/logout') { response.writeHead(302, { location: base }).end(); return; }
    if (url.pathname.startsWith('/admin/')) {
      const proxy = httpRequest(new URL(request.url, process.env.LOCAL_ADMIN_URL), { method: request.method, headers: request.headers }, (upstream) => {
        response.writeHead(upstream.statusCode, upstream.headers); upstream.pipe(response);
      });
      proxy.on('error', () => response.destroy()); proxy.end(body); return;
    }
    if (!url.pathname.startsWith('/v1/')) {
      const dist = resolve(import.meta.dirname, '../web/dist');
      const file = extname(url.pathname) ? resolve(dist, `.${decodeURIComponent(url.pathname)}`) : resolve(dist, 'index.html');
      if (!file.startsWith(`${dist}/`)) { json(404, {}); return; }
      const types = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' };
      response.writeHead(200, { 'content-type': types[extname(file)] ?? 'application/octet-stream' }).end(await readFile(file)); return;
    }
    await route({ headers: request.headers, rawPath: new URL(request.url, 'http://localhost').pathname,
      body, isBase64Encoded: false,
      requestContext: { http: { method: request.method } } }, response, {
      pool, intake: new Intake(db, process.env.CONTROL_TABLE), upstream: transport, now,
      origin: process.env.WEB_ORIGIN,
      respond(output, metadata) { response.writeHead(metadata.statusCode, metadata.headers); return output; },
    });
  })().catch((error) => { response.destroy(); process.stderr.write(`${error.name}\n`); });
});
server.listen(0, '127.0.0.1');
await once(server, 'listening');
base = `http://127.0.0.1:${server.address().port}`;
await writeFile(process.env.LOCAL_ROUTER_READY, JSON.stringify({ pid: process.pid,
  url: base, node: process.version,
  nativeBundleExportSmoke: { status: smokeStatus, code: 'invalid_api_key' } }));
process.on('SIGTERM', () => { server.closeAllConnections(); server.close(() => { client.destroy(); process.exit(0); }); });
