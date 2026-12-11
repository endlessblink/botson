// Noam 2026-12-11: "אני מקווה מאוד שחיברת את זה לעדכון אוטומטי מאחורי הקלעים".
// The phone app keeps the page open in the background; returning to it must load the current one.
const { test, expect } = require('@playwright/test');

async function leaveFor(page, seconds) {
  await page.evaluate((s) => {
    const set = (hidden) => {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
      document.dispatchEvent(new Event('visibilitychange'));
    };
    const real = Date.now;
    set(true);
    Date.now = () => real() + s * 1000;
    set(false);
    Date.now = real;
  }, seconds);
  await page.waitForTimeout(1500);
}

test('the questions page refreshes when the operator comes back to it', async ({ page }) => {
  await page.goto('/login');
  await page.getByLabel(/password|סיסמה/i).fill('playwright-secret');
  await page.getByRole('button').click();
  await expect(page).not.toHaveURL(/\/login$/);
  await page.goto('/questions');
  await page.evaluate(() => { window.stale = true; });
  const stale = () => page.evaluate(() => window.stale === true);

  await leaveFor(page, 5);
  expect(await stale()).toBe(true); // a glance at another app changes nothing

  await page.evaluate(() => document.getElementById('sheet').showModal());
  await leaveFor(page, 600);
  expect(await stale()).toBe(true); // an open question is never lost
  await page.evaluate(() => { document.getElementById('sheet').close(); document.activeElement.blur(); });

  await leaveFor(page, 600);
  expect(await stale()).toBe(false);
});
