const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(require.resolve('playwright', { paths: [process.env.UAT_TOOLS_DIR] }));
const { UAT_ORIGIN, UAT_LOGIN, UAT_PASSWORD, UAT_CHROME, UAT_EVIDENCE_DIR } = process.env;
assert.ok(UAT_ORIGIN && UAT_LOGIN && UAT_PASSWORD && UAT_EVIDENCE_DIR);
const result = { steps: [] };
async function main() {
  fs.mkdirSync(UAT_EVIDENCE_DIR, { recursive: true });
  const browser = await chromium.launch({ executablePath: UAT_CHROME });
  try {
    result.browser = browser.version();
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    page.setDefaultTimeout(30000);
    let perInstanceReads = 0;
    page.on('request', request => {
      if (/\/api\/v1\/databases\/\d+\/(health|status|alerts)\//.test(request.url())) perInstanceReads++;
    });
    await page.goto(UAT_ORIGIN + '/login');
    await page.getByLabel('用户名', { exact: true }).fill(UAT_LOGIN);
    await page.getByLabel('密码', { exact: true }).fill(UAT_PASSWORD);
    await page.locator('button[type=submit]').click();
    await page.waitForFunction(() => !!localStorage.getItem('auth_token'));
    const inventory = page.waitForResponse(resp => new URL(resp.url()).pathname === '/api/v1/databases/'
      && new URL(resp.url()).searchParams.has('summary'));
    await page.goto(UAT_ORIGIN + '/databases');
    const response = await inventory;
    assert.equal(response.status(), 200);
    const start = performance.now();
    const entries = (await response.json()).databases.filter(row => row.name.startsWith('HA-Lab-'));
    assert.equal(entries.length, 1200);
    result.fresh = entries.filter(row => row.collection.state === 'fresh').length;
    assert.ok(result.fresh >= 1188, 'at least 99% of the monitored inventory must be fresh');
    const chosen = entries.findLast(row => row.collection.state === 'fresh');
    const search = page.getByPlaceholder(/搜索.*(实例|数据库|名称)/).last();
    await search.fill(chosen.name);
    const row = page.getByRole('row').filter({ hasText: chosen.name });
    await row.waitFor();
    result.searchAndRenderMs = Math.round(performance.now() - start);
    assert.equal(perInstanceReads, 0, 'inventory must avoid per-instance requests');
    result.perInstanceReads = perInstanceReads;
    await page.screenshot({ path: path.join(UAT_EVIDENCE_DIR, 'inventory.png') });
    result.steps.push('登录、核对 1200 个实例及新鲜度并筛选目标');
    await row.getByText(chosen.name, { exact: true }).click();
    await page.waitForURL(/\/databases\/\d+/);
    await page.getByText(chosen.name, { exact: true }).first().waitFor();
    await page.getByText('采集新鲜度', { exact: true }).first().waitFor();
    await page.getByText('最后成功', { exact: true }).first().waitFor();
    result.steps.push('通过清单打开实例详情并查看最近成功采集时间');
    await page.locator('a[href$="/performance"]').filter({ hasText: '性能中心' }).first().click();
    await page.waitForURL(/\/databases\/\d+\/performance/);
    await page.getByRole('heading', { name: '性能中心', exact: true }).first().waitFor();
    result.steps.push('进入目标实例的性能中心');
    result.passed = true;
  } finally {
    await browser.close();
    fs.writeFileSync(path.join(UAT_EVIDENCE_DIR, 'inventory.json'), JSON.stringify(result, null, 2) + '\n');
  }
}
main().catch(err => { console.error(String(err.message).replaceAll(UAT_PASSWORD, '[redacted]').slice(0, 650)); process.exitCode = 1; });
