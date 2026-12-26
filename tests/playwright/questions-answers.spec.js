// Phone flow check 2026-12-25: the page must say what really happened, and a draft that waits
// can be changed before it is approved. The server side is in test_phone_page_honest_answers.py;
// here the server's answers are played back, so the shared test data stays as it is.
const { test, expect } = require('@playwright/test');

test.use({ viewport: { width: 390, height: 844 } });

test.beforeEach(async ({ page }) => {
  await page.goto('/login');
  await page.getByLabel(/password|סיסמה/i).fill('playwright-secret');
  await page.getByRole('button').click();
  await expect(page).not.toHaveURL(/\/login$/);
  await page.goto('/questions');
});

const draft = (page) => page.evaluate(() => Object.values(ITEMS).find(i => i.ref.startsWith('m') && i.tone === 'wait').ref);
const question = (page) => page.evaluate(() => Object.values(ITEMS).find(i => i.ref.startsWith('b') && i.tone === 'wait').ref);
const answer = (route, status, body) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

test('a decision that ended differently is told in its own words, without "take back"', async ({ page }) => {
  await page.route('**/api/question-bank/action', r => answer(r, 200, { ok: true, note: 'השעה שלה כבר עברה' }));
  const ref = await question(page);
  await page.evaluate(x => { location.hash = 'waiting/' + x; }, ref);
  await page.locator('.card:visible .main').click();
  await expect(page.locator('#toast')).toContainText('השעה שלה כבר עברה');
  await expect(page.locator('#toast button')).toBeHidden();
});

test('a waiting draft is edited, moved and approved in one tap', async ({ page }) => {
  let sent = null;
  await page.route('**/api/calendar/*', r => { sent = r.request().postDataJSON(); return answer(r, 200, { status: 'ok' }); });
  const ref = await draft(page);
  await page.evaluate(x => { location.hash = 'waiting/' + x; }, ref);
  await expect(page.locator('.card:visible .line')).not.toContainText('בוטי'); // it is a WhatsApp post already
  await page.locator('.card:visible .line').click();
  await expect(page.locator('#sheet-actions .dark')).toHaveCount(1); // one main button: approve
  await page.locator('#sheet-edit').fill('איזה ריח מזכיר לכם את הבית?');
  await expect(page.locator('#sheet-actions .dark')).toContainText('17:00');
  await page.locator('#sheet-time').fill('18:15');
  await expect(page.locator('#sheet-actions .dark')).not.toContainText('17:00'); // never promises the old time
  await page.locator('#sheet-actions .dark').click();
  await expect(page.locator('#toast')).toBeVisible();
  expect(sent).toEqual({ status: 'scheduled', text: 'איזה ריח מזכיר לכם את הבית?', scheduled_time: '18:15' });
});

test('a time that passed, a taken time and a post that went out are explained', async ({ page }) => {
  const ref = await draft(page);
  await page.evaluate(x => { location.hash = 'waiting/' + x; }, ref);
  const line = page.locator('.card:visible .err');
  for (const [detail, words] of [[{ error: 'past_due' }, /כבר עברה/], [{ error: 'slot_clash' }, /בשעה הזאת/], ['already_sent', /כבר פורסם/]]) {
    await page.unrouteAll();
    await page.route('**/api/calendar/*', r => answer(r, 409, { detail }));
    await page.locator('.card:visible .main').click();
    await expect(line).toHaveText(words);
  }
});

test('the test notification says so when there is no connection, and can be tried again', async ({ page }) => {
  await page.route('**/api/push/test', r => r.abort());
  await page.evaluate(() => { location.hash = 'more'; el('push').hidden = false; el('push-ready').hidden = false; });
  const button = page.locator('#push-ready button');
  await button.click();
  await expect(button).toHaveText(/השתבש/);
  await expect(button).toBeEnabled();
});
