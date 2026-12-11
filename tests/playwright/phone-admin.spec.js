// Noam 2026-12-11: he hardly uses the desktop, so settings and games live on the phone.
// Every save is answered here by the test, so the project's own settings file is never touched.
const { test, expect } = require('@playwright/test');

test.use({ viewport: { width: 390, height: 844 } });

let sent;
test.beforeEach(async ({ page }) => {
  sent = [];
  await page.route(/\/api\/(phone|settings|handler-routing|calendar)/, (route) => {
    sent.push({ path: new URL(route.request().url()).pathname, body: route.request().postDataJSON() });
    return route.fulfill({ json: { status: 'ok' } });
  });
  await page.goto('/login');
  await page.getByLabel(/password|סיסמה/i).fill('playwright-secret');
  await page.getByRole('button').click();
  await expect(page).not.toHaveURL(/\/login$/);
});

const sideways = (page) => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);

test('settings: every part opens, and a change saves by itself and says so', async ({ page }) => {
  await page.goto('/questions#more');
  await page.locator('#s-more a[href="#settings"]').click();
  for (const part of await page.locator('#s-settings details').all()) {
    await part.locator('summary').click();
    expect(await sideways(page)).toBe(false);
  }
  await page.locator('[data-key="roundup"] label').last().click();
  await expect(page.locator('#toast')).toContainText('פועל');
  expect(sent.pop()).toEqual({ path: '/api/phone/feature', body: { key: 'roundup', state: 'main' } });
  await page.locator('#s-settings input[name=prompt_reply]').fill('4');
  await page.locator('#s-settings form').first().getByRole('button').click();
  await expect.poll(() => sent.at(-1).body.prompt_reply).toBe(4);
  await page.locator('#s-settings input[name=date]').fill('2099-01-02');
  await page.locator('#s-settings input[name=name]').fill('יום בדיקה');
  await page.locator('#s-settings form').last().getByRole('button').click();
  await expect(page.locator('#quiet-list')).toContainText('יום בדיקה');
  await expect(page.locator('body')).not.toContainText('חסר טקסט');
  await page.goBack();
  await expect(page.locator('#s-more')).toBeVisible();
});

test('a change that was not saved goes back and says so', async ({ page }) => {
  await page.route('/api/phone/feature', (route) => route.fulfill({ status: 500, json: {} }));
  await page.goto('/questions#games');
  const game = page.locator('#s-games [data-key="free_games"]');
  const before = await game.locator('input:checked').inputValue();
  await game.locator('label').filter({ has: page.locator(`input:not([value="${before}"])`) }).first().click();
  await expect(page.locator('#toast')).toContainText('לא הצלחתי');
  await expect(game.locator('input:checked')).toHaveValue(before);
});

test('games: a game is planned from the phone, never too close to now', async ({ page }) => {
  await page.goto('/questions#home');
  await page.locator('#s-home a[href="#games"]').click();
  expect(await sideways(page)).toBe(false);
  const form = page.locator('#s-games form');
  const today = await form.locator('[name=date]').getAttribute('min');
  await form.locator('[name=date]').fill(today);
  await form.locator('[name=time]').fill('00:00');
  await form.getByRole('button').click();
  await expect(page.locator('#game-err')).toContainText('שעתיים');
  expect(sent).toEqual([]);
  await form.locator('[name=date]').fill('2099-01-03');
  await form.locator('[name=time]').fill('21:00');
  await form.locator('[name=where]').selectOption('test');
  await form.getByRole('button').click();
  await expect(page.locator('#toast')).toContainText('נקבע');
  await expect(page.locator('#s-week')).toBeVisible();
  expect(sent[0].body).toMatchObject({ message_type: 'trivia_round', target_group: 'test', scheduled_date: '2099-01-03', scheduled_time: '21:00' });
  expect(JSON.parse(sent[0].body.poll_options).question_count).toBeGreaterThan(0);
});
