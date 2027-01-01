// Noam 2026-12-11: "מישהו אבל השאיר, כאילו הגיש הצעה לאיבנט, ואני לא רואה את זה באפליקציה, למה?"
// Members' event requests, published events and Botti's trivia, on a phone. Nothing is really
// published here: the calls that would reach a group or Botti are answered by the test.
const { test, expect } = require('@playwright/test');

test.use({ viewport: { width: 390, height: 844 } });
test.describe.configure({ mode: 'serial' });

const TRIVIA = { status: 'pending', gameDate: '2026-12-11', when: 'יום שישי 20:30', questions: [{ question: 'איזה סרט יצא קודם?', options: ['הראשון', 'השני'] }] };
let trivia;
let wa;

test.beforeEach(async ({ page }) => {
  trivia = { ...TRIVIA };
  wa = 'WORKING';
  await page.route('**/api/botti/trivia', async (route) => {
    if (route.request().method() === 'POST') trivia = { ...trivia, status: route.request().postDataJSON().approve ? 'approved' : 'cancelled' };
    await route.fulfill({ json: trivia });
  });
  await page.route('**/api/whatsapp/pins', route => route.fulfill({ json: { status: 'OFF' } }));
  await page.route('**/api/whatsapp/status', route => route.fulfill({ json: { status: wa } }));
  await page.goto('/login');
  await page.getByLabel(/password|סיסמה/i).fill('playwright-secret');
  await page.getByRole('button').click();
  await expect(page).not.toHaveURL(/\/login$/);
  await page.goto('/questions');
});

const sideways = (page) => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);

test('a waiting request is counted on the home screen, listed, and opens as a card', async ({ page }) => {
  await expect(page.locator('#s-home a[href="#waiting"] .n')).toHaveText('5');
  await page.locator('#s-home a[href="#events"]').click();
  await expect(page.locator('#s-events')).toContainText('1 מגיעים, 1 אולי');
  await expect(page.locator('#s-events')).not.toContainText('אירוע שכבר עבר');
  await page.locator('#s-events a.day').first().click();
  const card = page.locator('.card:visible');
  await expect(card).toContainText('מפגש חברתי ואולי משחקי קופסא');
  await expect(card).toContainText('דנה');
  await expect(card).toContainText('פאב בתל אביב');
  expect(await sideways(page)).toBe(false);
});

test('editing saves without publishing, and a wrong field is said in words', async ({ page }) => {
  await page.goto('/questions#waiting');
  await page.locator('.card:visible .pair button').nth(1).click();
  const form = page.locator('#ev-edit');
  await expect(form.locator('[name=title]')).toHaveValue('מפגש חברתי ואולי משחקי קופסא');
  await expect(form.locator('[name=online_link]')).toBeHidden();
  await form.locator('[name=title]').fill('');
  await form.locator('.dark').click();
  await expect(form.locator('.ev-err')).not.toBeEmpty();
  await form.locator('[name=title]').fill('ערב משחקי קופסה');
  await form.locator('[name=event_time]').fill('20:15');
  await form.locator('.dark').click();
  await expect(page.locator('#toast')).toContainText('עוד לא פורסם');
  await expect(page.locator('.card:visible h2')).toHaveText('ערב משחקי קופסה');
  await expect(page.locator('.card:visible')).toContainText('20:15');
});

test('publishing takes two taps; a publish that broke is not offered again', async ({ page }) => {
  let calls = 0;
  await page.route('**/api/events/requests/*/approve', (route) => { calls += 1; return route.fulfill({ status: 500, body: '' }); });
  await page.goto('/questions#waiting');
  const main = page.locator('.card:visible .main');
  await main.click();
  expect(calls).toBe(0);
  await expect(main).toContainText('בטוח?');
  await main.click();
  await expect(page.locator('.card:visible .err')).toContainText('כדאי לבדוק בקבוצה');
  await expect(main).toBeDisabled();
  expect(calls).toBe(1);
});

test('rejecting takes two taps and moves to the next card', async ({ page }) => {
  await page.goto('/questions#waiting');
  await page.evaluate(() => { document.querySelectorAll('.ev-card')[1].id = 'second'; location.hash = 'waiting/' + document.getElementById('second').dataset.ref; });
  const reject = page.locator('#second .pair button').first();
  await reject.click();
  await reject.click();
  await expect(page.locator('#toast')).toContainText('נדחתה');
  await expect(page.locator('.ev-card')).toHaveCount(1);
  await expect(page.locator('.card:visible')).toHaveAttribute('data-ref', /^b/);
});

test('cancelling a published event asks whether to tell the groups', async ({ page }) => {
  let body;
  await page.route('**/api/events/*/cancel', (route) => { body = route.request().postDataJSON(); return route.fulfill({ json: { status: 'ok' } }); });
  await page.goto('/questions#events');
  await page.locator('#s-events details summary').click();
  await page.locator('#s-events details .do').click();
  await expect(page.locator('#ev-cancel')).toContainText('טיול בוקר בפארק');
  await page.locator('#ev-cancel .dark').click();
  await expect(page.locator('#toast')).toContainText('קיבלו הודעה');
  expect(body).toEqual({ tell: true });
});

test('the trivia is approved without its answers, and a lost WhatsApp shows on the home screen', async ({ page }) => {
  await expect(page.locator('#more-sub')).toHaveText('הטריוויה מחכה לאישור');
  await page.goto('/questions#more');
  await expect(page.locator('#wa-state')).toHaveText('מחובר לוואטסאפ');
  await page.locator('#trivia-list summary').click();
  await expect(page.locator('#trivia-list')).toContainText('איזה סרט יצא קודם?');
  await page.locator('#trivia-yes').click();
  await expect(page.locator('#trivia-state')).toContainText('ביום שישי 20:30');
  await expect(page.locator('#trivia-yes')).toBeHidden();
  wa = 'SCAN_QR_CODE';
  await page.reload();
  await expect(page.locator('#wa-fix')).toBeVisible();
  await expect(page.locator('#more-sub')).toHaveText('בוטי התנתק מוואטסאפ');
});

test('a tap on the trivia notification lands on the trivia, ready to approve', async ({ page }) => {
  await page.goto('/questions?trivia=2026-12-11#more/trivia');
  await expect(page.locator('#trivia-yes')).toBeInViewport();
  if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/trivia-tap.png` });
  await page.locator('#trivia-yes').click();
  await expect(page.locator('#trivia-state')).toContainText('ביום שישי 20:30');
});

test('the phone shows the trivia notification, with a sound by day and without one at night', async ({ page, context }) => {
  await context.grantPermissions(['notifications']);
  await page.goto('/questions#more');
  await page.evaluate(() => navigator.serviceWorker.ready.then(() => true));
  const cdp = await context.newCDPSession(page);
  const found = new Promise(resolve => cdp.on('ServiceWorker.workerRegistrationUpdated', e => e.registrations[0] && resolve(e.registrations[0].registrationId)));
  await cdp.send('ServiceWorker.enable');
  const registrationId = await found;
  const url = '/questions?trivia=2026-12-11#more/trivia';
  for (const silent of [false, true]) {
    await cdp.send('ServiceWorker.deliverPushMessage', { origin: new URL(page.url()).origin, registrationId, data: JSON.stringify({ title: 'בוטי: טריוויה', body: 'מחכה', url, silent }) });
    await expect.poll(() => page.evaluate(async () => (await (await navigator.serviceWorker.ready).getNotifications()).map(n => [n.title, n.data.url, n.silent])))
      .toEqual([['בוטי: טריוויה', url, silent]]);
  }
});

test('linking the pin connection: the home screen says so, a code appears, and it notices when linked', async ({ page }) => {
  let pins = 'SCAN_QR_CODE';
  trivia.status = 'approved';
  await page.route('**/api/whatsapp/pins', route => route.fulfill({ json: { status: pins } }));
  await page.route('**/api/whatsapp/pins/code', route => route.fulfill({ json: { code: 'ABCD-1234' } }));
  await page.goto('/questions#home');
  await page.reload();
  await expect(page.locator('#more-sub')).toHaveText('נעיצת האירועים בוואטסאפ מחכה לחיבור');
  await page.goto('/questions#more');
  // Noam 2026-12-11: "לא הבנתי איזה קוד ואיפה אני כותב אותו": the steps come before the code is asked for.
  await expect(page.locator('#pins-steps li')).toHaveCount(4);
  await expect(page.locator('#pins-steps')).toBeVisible();
  await expect(page.locator('#pins-state')).toContainText('בטלפון של בוטי');
  await page.locator('#pins-get').click();
  await expect(page.locator('#pins-digits')).toHaveText('ABCD-1234');
  expect(await sideways(page)).toBe(false);
  if (process.env.SHOTS) await page.locator('#pins').screenshot({ path: `${process.env.SHOTS}/pins.png` });
  pins = 'WORKING';
  await expect(page.locator('#pins-state')).toContainText('החיבור הצליח', { timeout: 10000 });
  await expect(page.locator('#pins-code')).toBeHidden();
  await expect(page.locator('#pins-steps')).toBeHidden();
  await expect(page.locator('#pins-get')).toBeHidden();
});
