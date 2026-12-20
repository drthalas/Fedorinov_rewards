'use strict';
// The worker provides a disposable origin and synthetic files, never a URL or
// a filesystem path from a Telegram message.
const fs=require('node:fs');
const {chromium}=require(process.argv[2]);
const plan=JSON.parse(fs.readFileSync(0,'utf8'));
const origin=plan.origin;
function fail(code){throw Error(code);}
function allowed(url){
  const u=new URL(url,origin);
  const path=decodeURIComponent(u.pathname).toLowerCase();
  return u.origin===origin && !u.username && !u.password && !path.includes('\\') &&
    !path.includes('%') && !path.split('/').includes('..') &&
    !plan.blocked.some(x=>path.startsWith(x)) && !path.endsWith('/open-folder');
}
function response(r){
  if(!r || !r.ok()) fail(r?.status()===404?'preview_page_missing':'preview_page_failed');
}
(async()=>{
  if(!/^http:\/\/127\.0\.0\.1:\d+$/.test(origin))fail('preview_isolation_failed');
  const browser=await chromium.launch({channel:'chrome',headless:true,
    args:['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']});
  try {
    const context=await browser.newContext({serviceWorkers:'block',acceptDownloads:false});
    let writes=0,denied=false;
    await context.routeWebSocket('**/*',ws=>ws.close());
    await context.route('**/*',route=>{
      const req=route.request();
      if(!allowed(req.url())){
        if(req.isNavigationRequest() || req.method()!=='GET')denied=true;
        return route.abort();
      }
      if(!['GET','HEAD'].includes(req.method())){
        if(!plan.browser_actions.length){denied=true;return route.abort();}
        writes++;
      }
      return route.continue();
    });
    const page=await context.newPage();
    let failed=false,saved=false;
    page.on('pageerror',()=>{failed=true;});
    page.on('console',message=>{
      if(message.type()==='error' && !message.text().startsWith('Failed to load resource:'))failed=true;
    });
    page.on('response',r=>{
      if(r.request().isNavigationRequest() && r.frame()===page.mainFrame()){
        saved=r.request().method()==='GET' && r.request().redirectedFrom()?.method()==='POST';
      }
      if(r.url().startsWith(origin+'/') && r.status()>=400 && !r.url().endsWith('/favicon.ico'))failed=true;
    });
    page.setDefaultTimeout(7500);
    page.on('dialog',dialog=>dialog.type()==='confirm'?dialog.accept():dialog.dismiss());
    const route=plan.browser_path;
    if(!allowed(route))fail('preview_isolation_failed');
    const menus={
      '/data-maintenance/enrichment/biographies':'Наполнение данных',
      '/data-maintenance/corrections':'Исправление данных',
      '/persons/import':'Импорт новых кавалеров'
    };
    if(menus[route]){
      response(await page.goto(origin+'/data-maintenance?menu=1'));
      const link=page.getByRole('link',{name:menus[route],exact:true});
      if(await link.getAttribute('href')!==route)fail('preview_menu_mismatch');
      const [navigation]=await Promise.all([page.waitForNavigation(),link.click()]);
      response(navigation);
      await page.waitForURL(u=>u.origin===origin && u.pathname===route);
    }else response(await page.goto(origin+route));
    for(const step of plan.browser_actions){
      if(step.action==='upload'){
        if(!Object.hasOwn(plan.fixtures,step.value))fail('preview_isolation_failed');
        await page.getByLabel(step.name,{exact:true}).setInputFiles(plan.fixtures[step.value]);
        continue;
      }
      const dialog=page.getByRole('dialog').or(page.getByRole('alertdialog'));
      const scope=await dialog.count()===1?dialog:page;
      const target=scope.getByRole(step.role,{name:step.name,exact:true});
      switch(step.action){
        case 'fill':await target.fill(step.value);break;
        case 'select':await target.selectOption({label:step.value});break;
        case 'check':await target.check();break;
        case 'uncheck':await target.uncheck();break;
        case 'click':{
          const href=await target.getAttribute('href');
          if(href && !allowed(href))fail('preview_isolation_failed');
          await target.click();
          break;
        }
        default:fail('preview_action_invalid');
      }
    }
    async function verify(){
      const term=(plan.edits||[]).some(e=>e.new.trim()==='<dt>'+plan.expect_text+'</dt>');
      const text=page.getByText(plan.expect_text,{exact:term});
      await (term?page.locator('dt').and(text):text).filter({visible:true}).first().waitFor();
      if(plan.absent_text && (await page.locator('body').innerText()).replace(/\s+/g,' ').includes(plan.absent_text.replace(/\s+/g,' ')))fail('preview_removed_text_present');
      if(plan.number==='ALE-551' && await page.locator('dt').filter({hasText:/^commit$/i}).count())fail('preview_removed_text_present');
      if(denied || !allowed(page.url()))fail('preview_isolation_failed');
      if(failed)fail('preview_page_failed');
    }
    await verify();
    // Reload only safe documents. Never submit the last POST twice.
    if(!plan.browser_actions.length || saved){
      response(await page.reload());
      await verify();
    }
    console.log(JSON.stringify({ok:true,writes,steps:plan.browser_actions.length}));
  }finally{await browser.close();}
})().catch(err=>{
  console.error(/^preview_[a-z_]+$/.test(err.message)?err.message:err.name==='TimeoutError'?'preview_browser_timeout':'preview_browser_failed');
  process.exitCode=1;
});
