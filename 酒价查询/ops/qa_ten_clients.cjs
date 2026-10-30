// Ten real browser contexts against a dedicated live QA storefront.
const { chromium } = require('C:/Users/LENOVO/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const assert = require('assert/strict');
const base = 'http://62.234.20.43';
const directory = path.resolve('docs/qa-ten-clients-2026-10-25');
fs.mkdirSync(directory, { recursive: true });
const stateFile = path.join(directory, 'state.private.json');
const save = () => fs.writeFileSync(stateFile, JSON.stringify(state, null, 2), { mode: 0o600 });
let state = fs.existsSync(stateFile) ? JSON.parse(fs.readFileSync(stateFile, 'utf8')) : {
  slug: 'qa-ten-' + Date.now().toString(36), owner: 'qa_owner_' + Date.now().toString(36),
  password: 'Qa' + crypto.randomBytes(12).toString('hex'), created: new Date().toISOString(),
  products: Array.from({ length: 10 }, (_, i) => ({ index: i, name: `验收${String(i+1).padStart(2,'0')}号专用酒`,
    price: 100 + i*17, cost: 40+i*3, box_price: (100+i*17)*6-30, box_qty: 6,
    initial_stock: 100, quantity: i%3+1, mode: i%4===3 ? '箱' : '瓶' })),
  clients: [], workers: [{ name:'李验收', username:'li', password:'li666', id:1 },
                         { name:'王验收', username:'wang', password:'wang666', id:2 }],
  errors: [], phases: []
};
save();
const privatePath = name => path.join(directory, name + '.private.json');
const output = value => { console.log(JSON.stringify(value)); };
let currentPage;
async function visit(page, route) {
  currentPage = page;
  const response = await page.goto(base + route, { waitUntil: 'networkidle' });
  assert.equal(response.status(), 200, 'GET ' + route);
  await page.locator('body').innerText(); // inspect rendered DOM before actions
  return response;
}
async function submit(page, button) {
  await Promise.all([page.waitForNavigation({ waitUntil:'networkidle' }), button.click()]);
}
async function fill(page, values) {
  for (const [name, value] of Object.entries(values)) await page.locator(`[name="${name}"]`).fill(String(value));
}
async function context(browser, name, mobile=false) {
  const saved = privatePath(name);
  const c = await browser.newContext({ viewport: mobile ? { width:390,height:844 } : { width:1365,height:900 },
    ...(fs.existsSync(saved) ? { storageState:saved } : {}) });
  c.on('page', p => { p.on('pageerror', e => { state.errors.push({client:name,message:e.message}); save(); });
    p.on('dialog', d => d.accept()); });
  return c;
}
async function store(c, name) { await c.storageState({ path:privatePath(name) }); }
async function screenshot(page, name) { await page.screenshot({path:path.join(directory,name+'.png'),fullPage:true}); }

(async () => {
  const phase = process.argv[2] || 'all';
  const browser = await chromium.launch({ headless:true, channel:'chrome' });
  try {
    if ((phase==='all'||phase==='setup') && !state.phases.includes('setup')) {
      const c = await context(browser,'owner'); const p = await c.newPage();
      if (!state.owner_registered) {
        await visit(p,'/admin/register');
        await fill(p,{shop_name:'验收专用店（请勿配送）',slug:state.slug,username:state.owner,pass:state.password,confirm:state.password});
        await submit(p,p.getByRole('button',{name:'创建并进入管理后台'}));
        assert.equal(new URL(p.url()).pathname,'/admin');
        state.owner_registered=true; await store(c,'owner'); save();
        output({stage:'owner_registered',slug:state.slug});
      }
      for (const product of state.products) {
        if(product.created) continue;
        await visit(p,'/admin/wine/add');
        await fill(p,{name:product.name,price:product.price,stock:product.initial_stock,box_price:product.box_price,
          box_qty:6,cost_price:product.cost,safety_stock:5,aroma:'浓香型',abv:'52%vol',origin:'验收专用',volume:'500ml',desc:'自动验收商品，请勿真实配送'});
        await p.locator('[name="category"]').selectOption({label:'白酒'});
        await submit(p,p.getByRole('button',{name:'保存',exact:true}));
        assert.equal(new URL(p.url()).pathname,'/admin/wines');
        product.created=true; save(); output({stage:'product_created',index:product.index});
      }
      for(const worker of state.workers) {
        if(worker.created) continue;
        await visit(p,'/admin/staff/add');
        await fill(p,{name:worker.name,phone:'1390000000'+worker.id,area:'广东省 / 深圳市 / 南山区'});
        await submit(p,p.getByRole('button',{name:'保存',exact:true}));
        assert.equal(new URL(p.url()).pathname,'/admin/staff');
        worker.created=true;save();
      }
      await visit(p,'/admin/wines'); await screenshot(p,'01-owner-products');
      await store(c,'owner'); await c.close(); state.phases.push('setup'); save();
    }
    if ((phase==='all'||phase==='orders') && !state.phases.includes('orders')) {
      assert(state.phases.includes('setup'));
      for (let i=0;i<10;i++) {
        const product=state.products[i], name='client'+i;
        let client=state.clients[i];
        if(!client) { client={number:i+1,username:'customer'+String(i+1).padStart(2,'0'),name:'验收顾客'+String(i+1).padStart(2,'0'),
          phone:'138000000'+String(i+1).padStart(2,'0'),product:product.name,mode:product.mode,quantity:product.quantity,
          expected_total:(product.mode==='箱'?product.box_price:product.price)*product.quantity,
          expected_bottles:product.quantity*(product.mode==='箱'?6:1),worker_id:i%2+1};state.clients[i]=client;save(); }
        if(client.ordered) continue;
        const c=await context(browser,name,i<5),p=await c.newPage();
        if(!client.registered) {
          await visit(p,'/s/'+state.slug); await visit(p,'/register');
          await fill(p,{username:client.username,name:client.name,phone:client.phone,pass:state.password});
          await p.getByLabel('省 / 自治区 / 直辖市').selectOption({label:'广东省'});
          await p.getByLabel('市 / 地区').selectOption({label:'深圳市'});
          await p.getByLabel('区 / 县').selectOption({label:'南山区'});
          await submit(p,p.getByRole('button',{name:'注册并登录'}));
          assert.equal(new URL(p.url()).pathname,'/customer');
          client.registered=true;await store(c,name);save();
        }
        await visit(p,'/s/'+state.slug);
        await p.locator(`a[href="/wine/${i}"]`).first().click();await p.waitForLoadState('networkidle');
        assert((await p.locator('.purchase-title').innerText()).includes(product.name));
        if(product.mode==='箱') await p.locator('button[data-mode="箱"]').click();
        for(let q=1;q<product.quantity;q++) await p.locator('.qty-big').filter({hasText:'＋'}).click();
        if(i%2===0) {
          await p.getByRole('button',{name:'加入购物车',exact:true}).click();
          await p.getByRole('status').filter({hasText:'已加入购物车'}).waitFor({state:'visible'});
          await submit(p,p.locator('a[href="/cart"]:visible').first());
        } else {
          await submit(p,p.getByRole('button',{name:'立即购买',exact:true}));
        }
        assert.equal(new URL(p.url()).pathname,'/cart');
        assert.equal(await p.locator('.cart-name').count(),1,'independent shopping cart');
        assert.equal(await p.locator('.cart-name').innerText(),product.name);
        await fill(p,{customer:client.name,phone:client.phone,district:'广东省 / 深圳市 / 南山区',
          address:`验收专用不配送路${i+1}号`,remark:'自动验收测试单，请勿实际配送'});
        await screenshot(p,'cart-'+String(i+1).padStart(2,'0'));
        await submit(p,p.locator('form[action="/order/create"]').getByRole('button',{name:'提交订单',exact:true}));
        assert.equal(new URL(p.url()).pathname,'/order/create');
        assert((await p.locator('body').innerText()).includes('已为您安排'));
        await visit(p,'/customer/orders');
        assert.equal(await p.locator('.deliver-card').count(),1,'each customer sees one own order');
        const body=await p.locator('.deliver-card').innerText();
        assert(body.includes(product.name));
        const match=body.match(/订单 #(\d+)/);assert(match);client.order_id=Number(match[1]);
        client.ordered=true;await store(c,name);save();
        await screenshot(p,'order-'+String(i+1).padStart(2,'0'));await c.close();
        output({stage:'customer_ordered',client:i+1,product:product.name,order_id:client.order_id,amount:client.expected_total,mode:client.mode,quantity:client.quantity});
      }
      state.phases.push('orders');save();
    }
    if ((phase==='all'||phase==='fulfill') && !state.phases.includes('fulfill')) {
      assert(state.phases.includes('orders'));
      const owner=await context(browser,'owner'),op=await owner.newPage();
      await visit(op,'/admin/orders?t=all');
      assert.equal(await op.locator('.stack > .card').count(),10,'owner sees ten orders');
      await screenshot(op,'02-owner-ten-pending');
      for(const client of state.clients) {
        if(client.assigned) continue;
        const button=op.locator(`button[data-oid="${client.order_id}"]`);
        await button.click();
        await Promise.all([op.waitForNavigation({waitUntil:'networkidle'}),
          op.locator(`#pop-${client.order_id}`).getByText(state.workers[client.worker_id-1].name,{exact:true}).click()]);
        client.assigned=true;save();
      }
      await screenshot(op,'03-owner-assigned');await owner.close();
      for(const worker of state.workers) {
        const key='worker'+worker.id,c=await context(browser,key,true),p=await c.newPage();
        if(!worker.logged_in) {
          await visit(p,'/admin/login?t=delivery');
          await fill(p,{shop_slug:state.slug,username:worker.username,pass:worker.password});
          await submit(p,p.getByRole('button',{name:'以业务员身份登录'}));
          assert.equal(new URL(p.url()).pathname,'/delivery/orders');
          worker.logged_in=true;await store(c,key);save();
        }
        await visit(p,'/delivery/orders');
        const pending=state.clients.filter(x=>x.worker_id===worker.id&&!x.delivered);
        assert.equal(await p.locator('.deliver-card').count(),pending.length,'worker sees own pending orders only');
        for(const client of state.clients.filter(x=>x.worker_id!==worker.id))
          assert(!(await p.locator('body').innerText()).includes(client.product),'other worker order is hidden');
        await screenshot(p,'worker-'+worker.id+'-pending');
        for(const client of pending) {
          for(const action of ['接单','开始配送','确认送达']) {
            const route=action==='确认送达'?`/delivery/order/${client.order_id}/done`:`/delivery/order/${client.order_id}/status`;
            const card=p.locator(`form[action="${route}"]`);
            await submit(p,card.getByRole('button',{name:action,exact:true}));
          }
          client.delivered=true;save();
          await visit(p,'/delivery/orders?t=done');
          await submit(p,p.locator(`form[action="/delivery/order/${client.order_id}/settle"] button`));
          client.settled=true;save();
          await visit(p,'/delivery/orders');
          output({stage:'delivery_settled',worker:worker.id,order:client.order_id,amount:client.expected_total});
        }
        await visit(p,'/delivery/orders?t=done');
        assert.equal(await p.locator('.deliver-card').count(),5);
        assert.equal(await p.locator('.badge').filter({hasText:'已结清'}).count(),5);
        await screenshot(p,'worker-'+worker.id+'-settled');await store(c,key);await c.close();
      }
      state.phases.push('fulfill');save();
    }
    if(phase==='all'||phase==='verify') {
      assert(state.phases.includes('fulfill'));
      for(let i=0;i<10;i++) {
        const c=await context(browser,'client'+i,i<5),p=await c.newPage();await visit(p,'/customer/orders');
        assert.equal(await p.locator('.deliver-card').count(),1);
        const card=await p.locator('.deliver-card').innerText();
        assert(card.includes(state.clients[i].product));assert(card.includes('货款已结清'));assert(card.includes('已配送'));
        await screenshot(p,'final-client-'+String(i+1).padStart(2,'0'));await c.close();
      }
      const c=await context(browser,'owner'),p=await c.newPage();
      await visit(p,'/admin/orders?t=all');assert.equal(await p.locator('.stack > .card').count(),10);
      assert.equal(await p.locator('.stack > .card .badge').filter({hasText:'已结清'}).count(),10);
      await screenshot(p,'04-owner-ten-completed');
      await visit(p,'/admin/orders?t=receivable');assert.equal(await p.locator('.stack > .card').count(),0);
      await visit(p,'/admin/wines');
      state.stock_checks=[];
      for(const product of state.products) {
        const client=state.clients[product.index];
        const row=p.locator('tbody tr').filter({hasText:product.name});
        const actual=Number(await row.locator('td').nth(4).innerText());
        const expected=product.initial_stock-client.expected_bottles;
        state.stock_checks.push({product:product.name,expected,actual});assert.equal(actual,expected,'stock '+product.name);
      }
      await screenshot(p,'05-owner-stock');
      state.expected_total=state.clients.reduce((sum,x)=>sum+x.expected_total,0);
      state.expected_bottles=state.clients.reduce((sum,x)=>sum+x.expected_bottles,0);
      state.expected_cost=state.clients.reduce((sum,x,i)=>sum+x.expected_bottles*state.products[i].cost,0);
      await visit(p,'/admin/report');state.report_text=await p.locator('body').innerText();
      state.report_stats=await p.locator('.stat').evaluateAll(nodes=>Object.fromEntries(nodes.map(n=>[
        n.querySelector('.lbl').innerText,Number(n.querySelector('.num').innerText.replace(/[^0-9.-]/g,''))])));
      assert.equal(state.report_stats['总营收'],state.expected_total);
      assert.equal(state.report_stats['应收账款'],0);
      await screenshot(p,'06-owner-report');
      await visit(p,'/admin/profit');
      state.profit_stats=await p.locator('.stat').evaluateAll(nodes=>Object.fromEntries(nodes.map(n=>[
        n.querySelector('.lbl').innerText,Number(n.querySelector('.num').innerText.replace(/[^0-9.-]/g,''))])));
      assert.equal(state.profit_stats['营收'],state.expected_total);
      assert.equal(state.profit_stats['成本'],state.expected_cost);
      assert.equal(state.profit_stats['毛利'],state.expected_total-state.expected_cost);
      await screenshot(p,'08-owner-profit');
      await visit(p,'/admin/staff');state.staff_text=await p.locator('body').innerText();await screenshot(p,'07-owner-staff');
      await c.close();
      state.expected_total=state.clients.reduce((sum,x)=>sum+x.expected_total,0);
      state.expected_bottles=state.clients.reduce((sum,x)=>sum+x.expected_bottles,0);
      state.finished=new Date().toISOString();state.phases.push('verified');save();
      assert.equal(state.errors.length,0,'JavaScript errors');
      const report={slug:state.slug,created:state.created,finished:state.finished,clients:state.clients,
        total:state.expected_total,bottles:state.expected_bottles,javascript_errors:state.errors,
        owner_report:state.report_text,staff_summary:state.staff_text,stock_checks:state.stock_checks,
        report_stats:state.report_stats,profit_stats:state.profit_stats,expected_cost:state.expected_cost,phases:state.phases};
      fs.writeFileSync(path.join(directory,'result.json'),JSON.stringify(report,null,2));
      output({result:'TEN_CLIENT_UI_OK',slug:state.slug,clients:10,orders:10,settled:10,total:state.expected_total,bottles:state.expected_bottles});
    }
  } catch(e) {
    state.last_error={message:e.message,stack:e.stack,time:new Date().toISOString()};save();
    if(currentPage&&!currentPage.isClosed()) await screenshot(currentPage,'failure').catch(()=>{});
    throw e;
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
