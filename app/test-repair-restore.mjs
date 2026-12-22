// Run against a separately started Next dev server; all API responses are mocked.
import {test} from 'node:test'
import assert from 'node:assert/strict'
import {chromium} from 'playwright-core'

test('refresh restores the selected demo without dispatching again', async () => {
  const browser = await chromium.launch({executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE, headless: true})
  const page = await browser.newPage()
  const id = 'a'.repeat(32)
  let posts = 0
  const demo = {id, mode:'offline', created_at:'2025-01-01T00:00:00Z', active:false,
    interrupted:false, job:{state:'awaiting_review', created_at:'2025-01-01T00:00:00Z',
      updated_at:'2025-01-01T00:00:01Z', verification_evidence:{status:'failed',
        baseline:{status:'passed',results:[{criterion:'backend_pytest',status:'passed',output:'8 passed'}]},
        results:[{criterion:'backend_pytest',status:'failed',output:'1 failed, 7 passed'}],
        review:{status:'not_executed',reason:'reviewer unavailable'}, sonar_reanalysis:{status:'not_executed'}}},
    events:[{sequence:1,at:'2025-01-01T00:00:00Z',event:'verification_baseline',details:{}}],
    report:{patch:'-old\n+new'}}
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname
    if (route.request().method() === 'POST') posts++
    const body = path === '/api/runs' ? {runs:[], root:'', model:''} :
      path === '/api/repair-demos' ? {demos:[demo]} : {status:'unchecked'}
    await route.fulfill({json:body})
  })
  try {
    await page.goto('http://127.0.0.1:3000/#workspace')
    await page.evaluate(value => sessionStorage.setItem('nightops.repair-demo', value), id)
    await page.reload()
    await page.getByText('Download morning report').waitFor()
    await page.getByText('Baseline Docker verification recorded').waitFor()
    await page.getByText('backend_pytest · failed · 1 failed, 7 passed').waitFor()
    await page.getByText('reviewer unavailable', {exact:true}).waitFor()
    assert.equal(await page.evaluate(() => sessionStorage.getItem('nightops.repair-demo')), id)
    await page.reload()
    await page.getByText('Download morning report').waitFor()
    assert.equal(await page.evaluate(() => sessionStorage.getItem('nightops.repair-demo')), id)
    assert.equal(posts, 0)
    await page.getByRole('button', {name:'New run'}).click()
    assert.equal(await page.evaluate(() => sessionStorage.getItem('nightops.repair-demo')), null)
  } finally {
    await browser.close()
  }
})
