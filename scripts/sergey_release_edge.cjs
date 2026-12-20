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
  await page.route('**/*',route=>{
    const req=route.request(),u=new URL(req.url());
    const submit=mode==='apply' && armed && req.method()==='POST' && u.pathname==='/updates/apply';
    const ok=u.origin===origin && (req.method()==='GET'||submit);
    if(ok && submit)armed=false;
    return ok?route.continue():route.abort();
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
    step('intent');
    const dir=path.dirname(prepared);
    const before=JSON.parse(fs.readFileSync(prepared,'utf8'));
    assert(before.backup && Math.abs(Date.now()/1000-before.at)<180);
    // Exclusive create, durable before dispatch. Existing intent forbids a second click.
    assert(path.dirname(intent)===dir && /^apply(-recovered)?-intent\.json$/.test(path.basename(intent)));
    fs.linkSync(prepared,intent);
    const fd=fs.openSync(dir,'r');
    try {fs.fsyncSync(fd);} finally {fs.closeSync(fd);}
    step('submit');
    armed=true;
    const [response]=await Promise.all([
      page.waitForResponse(r=>r.request().method()==='POST'&&new URL(r.url()).pathname==='/updates/apply'),
      button.click({noWaitAfter:true})
    ]);
    assert(response.ok() && (await response.json()).scheduled);
  }else{
    assert.equal(mode,'verify');
    step('version');
    assert((await page.locator('dt').filter({hasText:'Текущая версия'}).locator('+ dd').innerText()).startsWith(version));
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
  }
  step('done');
  console.log('PASS');
  process.exit(0);
})().catch(error=>{console.error(stage,error.name==='TimeoutError'?'timeout':'failed',Date.now()-started);process.exit(1);});
