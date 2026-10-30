const {chromium}=require('C:/Users/LENOVO/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
(async()=>{const b=await chromium.launch({headless:true,channel:'chrome'});try{
const c=await b.newContext({viewport:{width:390,height:844},storageState:'docs/qa-ten-clients-2026-10-25/client0.private.json'});
const p=await c.newPage();p.on('pageerror',e=>console.log('JS',e.message));p.on('console',m=>console.log('CONSOLE',m.type(),m.text()));
await p.goto('http://62.234.20.43/wine/0',{waitUntil:'networkidle'});
console.log(await p.locator('button').evaluateAll(ns=>ns.map(n=>({text:n.innerText,html:n.outerHTML,rect:JSON.stringify(n.getBoundingClientRect()),display:getComputedStyle(n).display,visibility:getComputedStyle(n).visibility}))));
const btn=p.getByRole('button',{name:'立即购买',exact:true});try{await btn.click({timeout:6000});}catch(e){console.log('CLICK',e.message)}
console.log('URL',p.url());await p.screenshot({path:'docs/qa-ten-clients-2026-10-25/debug.png',fullPage:true});
}finally{await b.close()}})();
