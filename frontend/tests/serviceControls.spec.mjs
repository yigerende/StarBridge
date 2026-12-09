import {test} from 'node:test'
import assert from 'node:assert/strict'
import path from 'node:path'
import {mkdirSync} from 'node:fs'
import {chromium} from '@playwright/test'
test('service switches close independently and remain usable on mobile',async()=>{
 const browser=await chromium.launch({headless:true,channel:'chrome'})
 const context=await browser.newContext({viewport:{width:1440,height:1000}})
 const root=path.resolve('../webui'),out=path.resolve('../.local/service-controls-ui');mkdirSync(out,{recursive:true})
 const rows=[['registration','注册'],['subscription','订阅'],['refund','代退']].map(([business,label])=>({business,label,enabled:true,stopping:false,active:2}))
 const writes=[],errors=[]
 await context.route('**/*',async route=>{
  const req=route.request(),p=new URL(req.url()).pathname
  if(p==='/'||p.startsWith('/assets/'))return route.fulfill({path:path.join(root,p==='/'?'index.html':p.slice(1))})
  if(req.method()==='PUT'&&p.startsWith('/api/admin/service-controls/')){
   const row=rows.find(r=>r.business===p.split('/').at(-1));assert.ok(row);const value=req.postDataJSON();writes.push([row.business,value.enabled]);row.enabled=value.enabled;row.active=0
   return route.fulfill({json:{...row,ended:2,released:14000}})
  }
  let json={items:[]}
  if(p==='/api/public')json={site:{name:'星桥',english_name:'StarBridge'},features:{},announcements:[],products:[]}
  if(p==='/api/me')json={id:'admin',role:'admin',name:'测试管理员',email:'admin@fixture.invalid',features:{},navigation:[],custom_menus:[]}
  if(p==='/api/admin/settings')json={features:{home:true,register:true,subscribe:true,refund:true,orders:true},site:{name:'星桥'},security:{},mail:{},tiers:{items:[]}}
  if(p==='/api/admin/service-controls')json={items:rows}
  return route.fulfill({json})
 })
 try{
  const page=await context.newPage();page.on('pageerror',e=>errors.push(e.message))
  await page.goto('http://127.0.0.1:18970/#/admin/settings')
  await page.getByRole('button',{name:'功能开关',exact:true}).click()
  const section=page.locator('.service-controls');await section.getByRole('heading',{name:'业务总开关'}).waitFor()
  assert.deepEqual(await section.locator('.service-row strong').allTextContents(),['注册办理','订阅办理','代退办理'])
  const sub=section.locator('.service-row').filter({hasText:'订阅办理'})
  await sub.getByRole('button',{name:'关闭业务'}).click();await section.getByRole('button',{name:'关闭并结束订单'}).click()
  await sub.getByRole('button',{name:'开启业务'}).waitFor()
  assert.deepEqual(writes,[['subscription',false]])
  assert.equal(rows[0].enabled,true);assert.equal(rows[2].enabled,true)
  await page.screenshot({path:path.join(out,'desktop.png'),fullPage:true})
  await page.setViewportSize({width:390,height:844});assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1),false)
  await page.screenshot({path:path.join(out,'mobile.png'),fullPage:true})
  assert.deepEqual(errors,[])
 }finally{await browser.close()}
})
