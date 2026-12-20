// Only the per-execution Edge profile on the physical test PC via the local SSH tunnel.
'use strict';
const {chromium}=require(process.argv[2]);
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const [port,mode,version,checksum,pilot,prepared,intent]=process.argv.slice(3);
let stage='connect';
const started=Date.now();
function step(name) {
  stage=name;
  console.error('step',name,Date.now()-started);
}
const origin='http://127.0.0.1:8080';
(async()=>{
  const browser=await chromium.connectOverCDP('http://127.0.0.1:'+port,{timeout:30000});
  if(mode==='close'){
    const session=await browser.newBrowserCDPSession();
    await session.send('Browser.close').catch(()=>{});
    console.log('PASS');
    process.exit(0);
  }
  step('page');
  const context=browser.contexts()[0];
  const page=await context.newPage();
  page.setDefaultTimeout(45000);
  page.setDefaultNavigationTimeout(60000);
  async function visit(url){
    const response=await page.goto(url,{waitUntil:'domcontentloaded'});
    assert(response && response.ok() && new URL(page.url()).origin===origin);
  }
  let armed=false;
  let blockedIntent=false;
  await page.route('**/*',route=>{
    const req=route.request(),u=new URL(req.url());
    if(u.origin!==origin)return route.abort();
    if(req.method()==='GET')return route.continue();
    if(mode!=='apply'||!armed||req.method()!=='POST'||u.pathname!=='/updates/apply')return route.abort();
    armed=false;
    // The browser has actually submitted the form, but no bytes have yet
    // reached the updater. Persist intent here so UI timeouts remain retryable.
    step('intent');
    try{
      const dir=path.dirname(prepared);
      const before=JSON.parse(fs.readFileSync(prepared,'utf8'));
      assert(before.backup && Math.abs(Date.now()/1000-before.at)<180);
      assert(path.dirname(intent)===dir && /^apply(-recovered)?-intent\.json$/.test(path.basename(intent)));
      fs.linkSync(prepared,intent);
      const fd=fs.openSync(dir,'r');
      try {fs.fsyncSync(fd);} finally {fs.closeSync(fd);}
    }catch{
      blockedIntent=true;
      return route.abort();
    }
    step('submit');
    return route.continue();
  });
  await visit(origin+'/legacy?tab=about');
  if(mode==='apply'){
    step('manifest');
    await page.getByRole('link',{name:'Проверить обновления',exact:true}).click();
    const block=page.locator('.update-block');
    await block.getByText('Доступно обновление '+version+'.',{exact:true}).waitFor();
    step('checksum');
    assert.equal((await page.locator('.update-block details p').allTextContents()).some(t=>t.trim()===checksum),true);
    step('form');
    const form=block.locator('form[data-update-form]');
    const action=new URL(await form.getAttribute('action'),origin);
    assert.equal(action.origin,origin);
    assert.equal(action.pathname,'/updates/apply');
    const checkbox=form.locator('input[name=confirm_update]');
    await checkbox.check();
    const button=form.getByRole('button',{name:'Обновить',exact:true});
    await button.click({trial:true});
    assert(await checkbox.isChecked());
    page.once('dialog',async dialog=>{
      if(dialog.type()==='confirm' && dialog.message().includes('Установить обновление'))await dialog.accept();
      else await dialog.dismiss();
    });
    armed=true;
    const isApply=r=>r.method()==='POST'&&new URL(r.url()).pathname==='/updates/apply';
    const [response]=await Promise.all([
      Promise.race([page.waitForResponse(r=>isApply(r.request())),
                    page.waitForEvent('requestfailed',{predicate:isApply}).then(()=>null)]),
      button.click({noWaitAfter:true})
    ]);
    assert(!blockedIntent && !armed && response && response.ok() && (await response.json()).scheduled);
  }else{
    assert.equal(mode,'verify');
    step('version');
    const about=page.locator('.legacy-about-tab');
    assert.equal((await about.locator('dt').filter({hasText:'Текущая версия'}).locator('+ dd').innerText()).split('·')[0].trim(),version);
    async function labels(){
      for(const [kind,text] of JSON.parse(prepared||'[]')){
        const element=about.locator(kind==='term'?'dt':'.about-team-role');
        await element.and(page.getByText(text,{exact:true})).waitFor({state:'visible'});
      }
    }
    await labels();
    if(pilot==='yes'){
      assert.equal(await page.locator('dt').filter({hasText:/^Commit$/i}).count(),0);
      await page.getByText('Режим работы',{exact:true}).first().waitFor();
      await page.getByText('Разработка проекта',{exact:true}).waitFor();
    }
    step('rewards');
    await visit(origin+'/legacy?tab=rewards');
    const entries=page.locator('button[data-select-url]');
    await entries.first().waitFor({state:'attached'});
    const targets=await entries.evaluateAll(nodes=>nodes.slice(0,12).map(node=>node.getAttribute('data-select-url')));
    let loaded=false;
    for(const href of targets){
      step('person');
      const target=new URL(href,origin);
      assert.equal(target.origin,origin);assert.equal(target.pathname,'/legacy');
      await visit(target.href);
      await page.locator('.legacy-person-title').first().waitFor();
      step('photo');
      await page.waitForLoadState('load');
      loaded=await page.locator('img.legacy-photo').evaluateAll(images=>images.some(img=>img.complete && img.naturalWidth>0));
      if(loaded)break;
    }
    assert(loaded);
    step('return');
    await visit(origin+'/legacy?tab=about');
    await labels();
  }
  step('done');
  console.log('PASS');
  process.exit(0);
})().catch(error=>{console.error(stage,error.name==='TimeoutError'?'timeout':'failed',Date.now()-started);process.exit(1);});
