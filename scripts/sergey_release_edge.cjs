// Only the per-execution Edge profile on the physical test PC via the local SSH tunnel.
'use strict';
const {chromium}=require(process.argv[2]);
const assert=require('node:assert/strict');
const [port,mode,version,checksum,pilot]=process.argv.slice(3);
const origin='http://127.0.0.1:8080';
(async()=>{
  const browser=await chromium.connectOverCDP('http://127.0.0.1:'+port,{timeout:12000});
  const context=browser.contexts()[0];
  const page=await context.newPage();
  page.setDefaultTimeout(18000);
  await page.route('**/*',route=>{
    const req=route.request(),u=new URL(req.url());
    const ok=u.origin===origin && (req.method()==='GET'||(mode==='apply' && req.method()==='POST' && u.pathname==='/updates/apply'));
    return ok?route.continue():route.abort();
  });
  await page.goto(origin+'/legacy?tab=about');
  if(mode==='apply'){
    await page.getByRole('link',{name:'Проверить обновления',exact:true}).click();
    await page.getByText('Доступно обновление '+version+'.',{exact:true}).waitFor();
    assert.equal((await page.locator('.update-block details p').allTextContents()).some(t=>t.trim()===checksum),true);
    await page.locator('input[name=confirm_update]').check();
    page.once('dialog',async dialog=>{
      if(dialog.type()==='confirm' && dialog.message().includes('Установить обновление'))await dialog.accept();
      else await dialog.dismiss();
    });
    const requested=page.waitForRequest(r=>r.method()==='POST'&&new URL(r.url()).pathname==='/updates/apply');
    await page.getByRole('button',{name:'Обновить',exact:true}).click({noWaitAfter:true});
    await requested;
  }else{
    assert.equal(mode,'verify');
    assert((await page.locator('dt').filter({hasText:'Текущая версия'}).locator('+ dd').innerText()).startsWith(version));
    if(pilot==='yes'){
      assert.equal(await page.locator('dt').filter({hasText:/^Commit$/i}).count(),0);
      await page.getByText('Режим работы',{exact:true}).first().waitFor();
      await page.getByText('Разработка проекта',{exact:true}).waitFor();
    }
    await page.goto(origin+'/legacy?tab=rewards');
    const entries=page.locator('button[data-select-url]');
    const count=Math.min(await entries.count(),12);
    let loaded=false;
    for(let i=0;i<count && !loaded;i++){
      const target=new URL(await entries.nth(i).getAttribute('data-select-url'),origin);
      assert.equal(target.origin,origin);assert.equal(target.pathname,'/legacy');
      await page.goto(target.href);
      await page.locator('.legacy-person-title').first().waitFor();
      const image=page.locator('img.legacy-photo').first();
      if(await image.count())loaded=await image.evaluate(img=>img.complete && img.naturalWidth>0);
    }
    assert(loaded);
    await page.goto(origin+'/legacy?tab=about');
    // Close only our isolated CDP browser, not the user's normal Edge profile.
    const session=await browser.newBrowserCDPSession();
    await session.send('Browser.close').catch(()=>{});
  }
  console.log('PASS');
  process.exit(0);
})().catch(()=>process.exit(1));
