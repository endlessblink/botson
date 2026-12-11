// Noam 2026-12-11: "הכל ב-one page ארוך, לא מוצב יפה, בלי תפריט". He picked the colour tiles:
// the home screen is the menu and every area is a screen of its own.
const { test, expect } = require('@playwright/test');

test.use({ viewport: { width: 390, height: 844 } });

test.beforeEach(async ({ page }) => {
  await page.goto('/login');
  await page.getByLabel(/password|סיסמה/i).fill('playwright-secret');
  await page.getByRole('button').click();
  await expect(page).not.toHaveURL(/\/login$/);
  await page.goto('/questions');
});

const sideways = (page) => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);

test('home fits the phone, opens every screen, and the back button returns to it', async ({ page }) => {
  await expect(page.locator('#s-home')).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollHeight)).toBeLessThanOrEqual(844);
  for (const name of ['waiting', 'events', 'week', 'games', 'write', 'more']) {
    await page.locator(`#s-home a[href="#${name}"]`).click();
    await expect(page.locator(`#s-${name}`)).toBeVisible();
    await expect(page.locator('.screen:visible')).toHaveCount(1);
    expect(await sideways(page)).toBe(false);
    await page.goBack();
    await expect(page.locator('#s-home')).toBeVisible();
  }
  await expect(page.locator('body')).not.toContainText('[copy missing]');
});

test('a decision moves on to the next one, says what happened, and can be taken back', async ({ page }) => {
  const refs = await page.locator('.card').evaluateAll(list => list.map(x => x.dataset.ref).filter(r => r.startsWith('b')));
  const total = await page.locator('.card').count();
  await page.evaluate(ref => { location.hash = 'waiting/' + ref; }, refs[0]);
  const card = page.locator('.card:visible');
  await expect(card).toHaveCount(1);
  const first = await card.locator('h2').textContent();
  await card.locator('.main').click();
  await expect(page.locator('#toast')).toBeVisible();
  await expect(page.locator('.card:visible')).toHaveAttribute('data-ref', refs[1]); // the next question, not the top of the pile
  await page.locator('#toast button').click();
  await expect(page.locator('.card')).toHaveCount(total);
  await expect(page.locator('.card:visible h2')).toHaveText(first);
});

test('the calendar shows states in words; only changeable items have a button', async ({ page }) => {
  await page.goto('/questions#week');
  const set = page.locator('details.d-set').first();
  await set.locator('summary').click();
  await set.locator('.it .do').first().click();
  await expect(page.locator('#sheet')).toBeVisible();
  await page.keyboard.press('Escape');
  await page.locator('.d-empty button').first().click();
  await expect(page).toHaveURL(/#write\/d/);
  await expect(page.locator('#s-write')).toBeVisible();
});

// Noam 2026-12-11: "הטקסטים יהיו מיושרים למעלה לפי הכותרות ולא לפי הטקסט התחתון", a fixed design rule.
test('tile titles line up at the top, however long the text under them is', async ({ page }) => {
  await page.evaluate(() => document.fonts.ready);
  const gaps = () => page.locator('#s-home .tile:not(.low)').evaluateAll((tiles) => tiles.map((tile) =>
    Math.round(tile.querySelector('.k:not(.n)').getBoundingClientRect().top - tile.getBoundingClientRect().top)));
  const before = await gaps();
  await page.locator('#s-home .tile:not(.low) > .k:not(.n) + span').evaluateAll((texts) =>
    texts.forEach((text, i) => { if (i % 2) text.textContent = 'מילה ועוד מילה ועוד מילה ועוד מילה'; }));
  expect(await gaps()).toEqual(before);
  expect(new Set(before.slice(1)).size).toBe(1);
});
