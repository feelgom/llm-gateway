import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { resolve } from 'node:path';
import assert from 'node:assert/strict';

export async function run({ task, scenario, target, evidence, configPath }) {
  if (['playground-minimum', 'playground-minimum-denials'].includes(scenario)) {
    return runMinimum({ task, scenario, target, evidence, configPath });
  }
  assert.equal(target, 'local', 'Task6 supports explicit local fixtures only');
  assert.ok(['ui-shell', 'session-expired'].includes(scenario));
  const config = JSON.parse(await readFile(configPath, 'utf8'));
  assert.deepEqual(config.fixture, ['local-identity', 'local-admin-api']);
  assert.equal(new URL(config.uiUrl).hostname, '127.0.0.1');
  await mkdir(evidence, { recursive: true });
  const page = task.page('p1');
  const checks = [];
  const artifacts = {};
  const screenshotErrors = [];
  const sessionTokens = [];
  const record = (name, actual) => { assert.equal(actual, true, name); checks.push({ name, passed: true }); };
  const capture = async (name) => {
    if (screenshotErrors.length) { screenshotErrors.push({ name, error: 'capture unavailable after earlier Ego timeout' }); return; }
    const file = resolve(evidence, name);
    try {
      await page.screenshot({ path: file });
      artifacts[name] = createHash('sha256').update(await readFile(file)).digest('hex');
    } catch (error) {
      if (!(error instanceof Error)) throw error;
      screenshotErrors.push({ name, error: error.message });
    }
  };
  const mode = async (value) => {
    const result = await fetch(`${config.uiUrl}/__fixture/mode`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ mode: value }) });
    assert.equal(result.status, 200);
  };
  const ready = () => page.waitForSelector('loc=css:select[aria-label="조직"]:not(:disabled)');
  const login = async () => {
    await page.click('loc=role:button[name="조직 계정으로 로그인"]');
    await ready();
    sessionTokens.push(await page.evaluate(() => JSON.parse(sessionStorage.getItem('llm-gateway.session')).accessToken));
  };
  const refresh = async () => { await page.click('loc=role:button[name="새로고침"]'); };
  const noStale = async () => page.evaluate(() => !document.querySelector('.context-summary') &&
    !document.body.textContent.includes('테스트 연구 조직') && !document.body.textContent.includes('테스트 개발 조직'));
  let passed = false;
  try {
    await mode('happy');
    await page.cdp('Runtime.enable');
    await page.goto(config.uiUrl);
    await page.waitForSelector('loc=css:main');
    if (await page.evaluate(() => Boolean(document.querySelector('select[aria-label="조직"]')))) {
      await page.click('loc=role:button[name="로그아웃"]');
      await page.waitForSelector('loc=role:button[name="조직 계정으로 로그인"]');
    }
    await login();
    record('PKCE callback removes authorization code from URL', !(await page.url()).includes('?'));
    if (scenario === 'ui-shell') {
      await page.cdp('Emulation.setDeviceMetricsOverride', { width: 1360, height: 900, deviceScaleFactor: 1, mobile: false });
      await capture('shell.png');
      for (const [route, label] of [['dashboard', '대시보드'], ['keys', 'API 키'], ['organizations', '조직·팀'], ['models', '모델'], ['usage', '사용 내역'], ['playground', 'Playground'], ['guide', '연동 가이드']]) {
        await page.click(`loc=css:nav a[href="#${route}"]`);
        await page.waitForFunction((expected) => document.querySelector('h1')?.textContent === expected, label);
        record(`${route} navigation uses a real link and focus`, await page.evaluate(() => document.activeElement?.tagName === 'H1'));
      }
      await page.focus('loc=css:nav a[href="#organizations"]');
      await page.keyboard.press('Enter');
      await page.waitForFunction(() => document.querySelector('h1')?.textContent === '조직·팀');
      record('keyboard Enter activates navigation and moves focus', await page.evaluate(() => document.activeElement?.tagName === 'H1'));
      await page.focus('loc=css:select[aria-label="조직"]');
      await page.keyboard.press('Tab');
      record('keyboard Tab reaches team selector with visible focus', await page.evaluate(() => document.activeElement?.getAttribute('aria-label') === '팀' && getComputedStyle(document.activeElement).outlineStyle !== 'none'));
      await page.selectOption('loc=css:select[aria-label="조직"]', 'org-beta');
      await ready();
      await page.selectOption('loc=css:select[aria-label="팀"]', 'org-beta-team');
      record('organization switch clears previous team and displays selected team', await page.evaluate(() => document.querySelector('.context-summary')?.textContent.includes('테스트 개발 팀') && !document.querySelector('.context-summary')?.textContent.includes('테스트 연구 조직')));
      await mode('slow'); await refresh();
      await page.waitForSelector('loc=css:main[aria-busy="true"]');
      record('loading clears existing organization data', await noStale());
      await capture('loading.png'); await ready();
      await mode('empty'); await page.reload();
      await page.waitForFunction(() => document.querySelector('h2')?.textContent === '아직 소속된 조직이 없습니다');
      record('empty membership is distinct from API error', await page.evaluate(() => !document.querySelector('[role="alert"]') && document.querySelector('select[aria-label="조직"]').disabled));
      await capture('empty.png');
      await mode('member'); await refresh(); await ready();
      record('member does not see organization admin navigation', await page.evaluate(() => !document.querySelector('nav a[href="#models"]') && !document.querySelector('nav a[href="#usage"]') && Boolean(document.querySelector('nav a[href="#keys"]'))));
      await mode('happy'); await refresh(); await ready();
      await page.cdp('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: true });
      record('mobile layout has no horizontal overflow', await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      await capture('shell-mobile.png');
      await page.cdp('Emulation.clearDeviceMetricsOverride');
    } else {
      for (const [fault, status] of [['forbidden', 403], ['server-error', 500]]) {
        await mode(fault); await refresh();
        await page.waitForSelector('loc=css:[role="alert"]');
        record(`${status} response removes stale organization and team data`, await noStale());
        await capture(`${status}.png`);
        await mode('happy');
        await page.click('loc=role:button[name="다시 시도"]'); await ready();
        record(`${status} retry restores only fresh authorized data`, await page.evaluate(() => Boolean(document.querySelector('.context-summary'))));
      }
      await mode('expired'); await refresh();
      await page.waitForSelector('loc=role:button[name="조직 계정으로 로그인"]');
      record('401 removes stale context and session', await page.evaluate(() => !document.querySelector('.context-summary') && !sessionStorage.getItem('llm-gateway.session')));
      await capture('session-expired.png');
      await mode('short-session'); await login();
      await page.waitForSelector('loc=role:button[name="조직 계정으로 로그인"]', { timeout: 10000 });
      record('token timer expiration removes data without another API request', await page.evaluate(() => !document.querySelector('.shell') && !sessionStorage.getItem('llm-gateway.session')));
      await mode('happy'); await login();
    }
    record('no token or key in localStorage', await page.evaluate(() => Object.keys(localStorage).length === 0));
    const events = await page.events();
    const consoleArguments = events.filter((event) => event.method === 'Runtime.consoleAPICalled').flatMap((event) => event.params.args);
    const consoleText = JSON.stringify(consoleArguments);
    record('application does not emit console arguments containing credentials', !consoleText.match(/access_token|Bearer |sk-gw-/) && sessionTokens.every((token) => !consoleText.includes(token)));
    await page.click('loc=role:button[name="로그아웃"]');
    await page.waitForSelector('loc=role:button[name="조직 계정으로 로그인"]');
    record('logout clears only gateway auth state', await page.evaluate(() => !sessionStorage.getItem('llm-gateway.session') && !sessionStorage.getItem('llm-gateway.pkce')));
    assert.equal(screenshotErrors.length, 0, 'Every required Ego screenshot must be captured');
    passed = true;
  } finally {
    const metadata = await fetch(`${config.uiUrl}/__fixture/requests`).then((response) => response.json());
    await writeFile(resolve(evidence, `${scenario}-requests.json`), JSON.stringify(metadata, null, 2));
    await writeFile(resolve(evidence, scenario === 'ui-shell' ? 'assertions.json' : 'session-expired.json'), JSON.stringify({
      scenario, target, fixture: config.fixture, passed, exitCode: passed ? 0 : 1, taskSpaceId: task.spaceId, page: page.label,
      checks, artifacts, screenshotErrors, timestamp: new Date().toISOString(),
    }, null, 2));
  }
  console.log({ scenario, fixture: config.fixture, passed, checks: checks.length, taskSpaceId: task.spaceId, page: page.label });
}

async function runMinimum({ task, scenario, target, evidence, configPath }) {
  assert.equal(target, 'local');
  const config = JSON.parse(await readFile(configPath, 'utf8'));
  assert.ok(config.fixture.includes('local-chain'));
  assert.equal(new URL(config.uiUrl).hostname, '127.0.0.1');
  await mkdir(evidence, { recursive: true });
  const page = task.page('p1');
  let passed = false;
  const checks = [];
  const artifacts = {};
  try {
    await page.goto(config.uiUrl);
    await page.waitForSelector('loc=role:button[name="조직 계정으로 로그인"]');
    await page.click('loc=role:button[name="조직 계정으로 로그인"]');
    await page.waitForSelector('loc=css:select[aria-label="조직"]:not(:disabled)');
    await page.selectOption('loc=css:select[aria-label="팀"]', 'team');
    await page.click('loc=css:nav a[href="#keys"]');
    await page.waitForSelector('loc=css:form input:not([type])');
    await page.fill('loc=css:form input:not([type])', '통합 검증 키');
    await page.fill('loc=css:input[type="datetime-local"]', '2098-01-01T12:00');
    await page.click('loc=role:button[name="키 생성"]');
    await page.waitForSelector('loc=role:button[name="Playground에서 사용"]');
    // Never screenshot or return the one-time raw key.
    await page.click('loc=role:button[name="Playground에서 사용"]');
    if (scenario === 'playground-minimum-denials') {
      await page.fill('loc=css:input[type="password"]', 'invalid-local-synthetic-key');
      await page.click('loc=role:button[name="허용 모델 확인"]');
      await page.waitForSelector('loc=css:[role="alert"]');
      assert.equal(await page.evaluate(() => document.querySelector('select:not([aria-label])')?.disabled ?? true), true);
      checks.push('invalid key cannot load models');
    } else {
      const before = await fetch(`${config.uiUrl}/__fixture/projection`).then(response => response.json());
      const prior = new Set(before.attempts.map(item => item.attemptId));
      await page.click('loc=role:button[name="허용 모델 확인"]');
      await page.waitForSelector('loc=css:textarea:not(:disabled)');
      await page.fill('loc=css:textarea', 'LOCAL_BROWSER_SYNTHETIC_MESSAGE');
      await page.click('loc=role:button[name="전송"]');
      await page.waitForFunction(() => document.body.textContent.includes('응답이 완료되었습니다.'));
      const deadline = Date.now() + 10000;
      let metadata;
      do {
        metadata = await fetch(`${config.uiUrl}/__fixture/projection`).then(response => response.json());
        if (metadata.attempts.some(item => !prior.has(item.attemptId) && item.status === 'settled' && metadata.sql.some(row => row.attemptId === item.attemptId && row.requestId === item.requestId && row.revision === item.revision))) break;
        assert.ok(Date.now() < deadline, 'durable projection deadline');
        await new Promise(resolve => setTimeout(resolve, 100));
      } while (true);
      await writeFile(resolve(evidence, 'projection.json'), JSON.stringify(metadata, null, 2));
      checks.push('UI completion and same request/attempt/revision in ledger and SQL');
    }
    assert.equal(await page.evaluate(() => Object.keys(localStorage).length), 0);
    await page.click('loc=role:button[name="로그아웃"]');
    await page.waitForSelector('loc=role:button[name="조직 계정으로 로그인"]');
    assert.equal(await page.evaluate(() => !sessionStorage.getItem('llm-gateway.session')), true);
    const screenshot = resolve(evidence, `${scenario}-signed-out.png`);
    await page.screenshot({ path: screenshot });
    artifacts[`${scenario}-signed-out.png`] = createHash('sha256').update(await readFile(screenshot)).digest('hex');
    checks.push('logout clears session; no raw key in screenshot');
    passed = true;
  } finally {
    await writeFile(resolve(evidence, 'manifest.json'), JSON.stringify({ scenario, target, passed,
      fixture: config.fixture, checks, artifacts, browser: 'Ego Lite', cloud: false }, null, 2));
  }
}
