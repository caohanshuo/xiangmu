// Read-only browser acceptance: fill address controls without submitting a form.
const { chromium } = require('C:/Users/LENOVO/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const fs = require('fs');
const path = require('path');
(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  try {
    const context = await browser.newContext({ viewport: { width: 1365, height: 900 } });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    const result = { checks: [] };
    for (const route of ['/', '/admin/login', '/admin/register', '/s/main', '/cart']) {
      const response = await page.goto('http://62.234.20.43' + route, { waitUntil: 'networkidle' });
      const style = await page.locator('link[rel="stylesheet"]').first().getAttribute('href');
      result.checks.push({ route, status: response.status(), style });
      if (response.status() !== 200 || !style.includes('v=41')) throw new Error('Page/version check failed: ' + route);
    }
    await page.goto('http://62.234.20.43/register', { waitUntil: 'networkidle' });
    // Observe rendered controls before selecting anything.
    result.rendered_selects = await page.locator('select').evaluateAll(nodes => nodes.map(n => ({
      label: n.getAttribute('aria-label'), options: n.options.length
    })));
    await page.getByLabel('省 / 自治区 / 直辖市').selectOption({ label: '广东省' });
    await page.getByLabel('市 / 地区').selectOption({ label: '深圳市' });
    await page.getByLabel('区 / 县').selectOption({ label: '南山区' });
    result.selected_address = await page.locator('input[name="district"]').inputValue();
    if (result.selected_address !== '广东省 / 深圳市 / 南山区') throw new Error('Address form value mismatch');
    await page.screenshot({ path: path.resolve('docs/live-region-desktop-2026-10-25.png'), fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    result.mobile_overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth);
    await page.screenshot({ path: path.resolve('docs/live-region-mobile-2026-10-25.png'), fullPage: true });
    result.javascript_errors = errors;
    fs.writeFileSync('docs/live-browser-2026-10-25.json', JSON.stringify(result, null, 2));
    console.log(JSON.stringify(result));
    if (errors.length || result.mobile_overflow) throw new Error('Browser layout or script errors');
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exit(1); });
