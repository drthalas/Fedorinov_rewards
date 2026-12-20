'use strict';
// A single document and its reload. No submitted actions, scripts, redirects or subresources.
const {chromium}=require(process.argv[2]);
const fs=require('node:fs');
const spec=JSON.parse(fs.readFileSync(0,'utf8'));
(async()=>{
  const origin='https://kavaleris-rewards.up.railway.app';
  const url=new URL(spec.path,origin);
  if(url.origin!==origin || url.username || url.password || url.hash)throw Error();
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try {
    const context=await browser.newContext({javaScriptEnabled:false,serviceWorkers:'block',
      acceptDownloads:false});
    const page=await context.newPage();
    await context.route('**/*',async route=>{
      const req=route.request();
      if(req.method()!=='GET'||req.url()!==url.href||req.resourceType()!=='document'
         ||req.frame()!==page.mainFrame()||req.redirectedFrom())return route.abort();
      // Prevent the browser from following even a same-origin redirect.
      const authorization='Basic '+Buffer.from(spec.username+':'+spec.password).toString('base64');
      const response=await route.fetch({headers:{authorization},maxRedirects:0,timeout:15000}).catch(()=>null);
      if(!response?.ok())return route.abort();
      return route.fulfill({response});
    });
    for(const reload of [false,true]){
      const res=await (reload?page.reload():page.goto(url.href));
      if(!res?.ok() || page.url()!==url.href)throw Error();
      const text=(await page.locator('body').innerText()).replace(/\s+/g,' ').trim();
      if(!text || (spec.anchor && !text.includes(spec.anchor.replace(/\s+/g,' ').trim()))){
        process.exitCode=2;
        return;
      }
    }
    console.log('PASS');
  }finally{await browser.close();}
})().catch(()=>{process.exitCode=1;});
