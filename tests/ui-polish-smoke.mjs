import assert from 'node:assert/strict'
import {createServer} from 'node:http'
import {readFileSync,mkdirSync} from 'node:fs'
import {chromium,webkit} from 'playwright'
const html=readFileSync('telegram_service/admin_ui.html')
const bots=[{id:'a',label:'Main bot',username:'mainbot',enabled:true},{id:'b',label:'Disabled bot',username:'otherbot',enabled:false}]
const alias=(alias,label,type,extra={})=>({alias,label,chat_type:type,bot_id:'a',chat_id:type==='private'?'123':'-100',enabled:true,bot_enabled:true,binding_id:'binding-'+alias,inbox_enabled:false,inbox_pending:0,...extra})
const aliases=[
 alias('group','Shopping','supergroup',{inbox_enabled:true}),
 alias('private','Alex','private',{inbox_enabled:true,inbox_pending:64}),
 alias('channel','News channel','channel'),
 alias('blocked','Blocked','private',{bot_id:'b',bot_enabled:false,inbox_enabled:true,inbox_pending:2}),
 alias('off','Other','group',{enabled:false}),
]
const writes=[]
const server=createServer(async(req,res)=>{
 const path=new URL(req.url,'http://fixture').pathname
 if(path==='/'){res.writeHead(200,{'Content-Type':'text/html'});res.end(html);return}
 let data
 if(path==='/admin/api/session')data={csrf_token:'fixture'}
 if(path==='/api/bots')data={bots}
 if(path==='/api/chat_aliases')data={chat_aliases:aliases}
 if(path==='/api/discovered')data={chats:[{title:'Ignored chat',chat_type:'group',chat_id:'-99',bot_id:'a',ignored:true,present:true,bot_enabled:true}]}
 if(path==='/api/sends')data={sends:[{chat_alias:'group',operation:'choices',send_id:'send-fixture',status:'partial',description:'fixture detail'}]}
 const match=/^\/api\/chat_aliases\/([^/]+)(?:\/(impact|inbox))?$/.exec(path)
 if(match){
  const r=aliases.find(a=>a.alias===match[1])
  if(r&&req.method==='GET'&&match[2]==='impact')data={binding_id:r.binding_id,inbox_enabled:r.inbox_enabled,inbox_pending:r.inbox_pending}
  if(r&&req.method==='PUT'){
   let body='';for await(const chunk of req)body+=chunk
   const payload=JSON.parse(body);writes.push({path,payload})
   if(match[2]==='inbox'){assert.equal(payload.expected_binding_id,r.binding_id);assert.equal(payload.confirm,true);r.inbox_enabled=payload.enabled;r.inbox_pending=0}
   else r.enabled=payload.enabled
   data=r
  }
 }
 res.writeHead(data?200:404,{'Content-Type':'application/json'});res.end(JSON.stringify(data??{error:'Unknown fixture: '+path}))
})
await new Promise(r=>server.listen(0,'127.0.0.1',r))
mkdirSync('ui-screenshots',{recursive:true})
try{
 for(const [engine,launcher] of [['chromium',chromium],['webkit',webkit]]){
  const browser=await launcher.launch({headless:true})
  try{
   for(const mode of ['light','dark']){
    const page=await browser.newPage({viewport:{width:1920,height:900},colorScheme:mode})
    const errors=[];page.on('pageerror',e=>errors.push(e.message))
    await page.goto('http://127.0.0.1:'+server.address().port)
    const row=name=>page.locator('tr[data-alias="'+name+'"]')
    await row('private').waitFor()
    assert.equal(await page.locator('#aliases table').count(),1)
    assert.deepEqual(await page.locator('#aliases .section-row').allTextContents(),['Private chats · 2','Groups · 2','Channels · 1'])
    assert.match(await row('blocked').innerText(),/Bot disabled/)
    assert.match(await row('blocked').innerText(),/Suspended/)
    assert.equal(await row('blocked').getByRole('button',{name:'Test'}).isDisabled(),true)
    assert.equal(await row('private').locator('td').nth(3).innerText(),'Text & choices')
    assert.equal(await row('group').locator('td').nth(3).innerText(),'Choices only')
    assert.equal(await row('group').locator('td').nth(4).innerText(),'0')
    assert.equal(await row('channel').locator('td').nth(4).innerText(),'—')
    assert.equal(await page.locator('#discovery').evaluate(el=>el.open),false)
    for(const width of [1920,1280,390]){
     await page.setViewportSize({width,height:900})
     const bounds=await page.locator('#aliases').boundingBox()
     if(width===1920)assert.ok(bounds.width<=1441&&Math.abs(bounds.x-(width-bounds.x-bounds.width))<=2,'centered Manager width')
     assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'page overflow')
     const buttons=page.locator('#aliases button.icon-action')
     assert.equal(await buttons.count(),aliases.length*2)
     assert.equal(await buttons.locator('svg').count(),aliases.length*2,'localization must preserve every action SVG')
     const glyphs=await buttons.evaluateAll(els=>els.map(el=>{
       const svg=el.querySelector('svg'),r=svg?.getBoundingClientRect(),b=el.getBoundingClientRect(),style=svg&&getComputedStyle(svg)
       return Boolean(svg&&r.width>=16&&r.height>=16&&r.left>=b.left&&r.right<=b.right&&style.visibility==='visible'&&style.stroke!=='none'&&svg.querySelector('path')?.getBBox().width>0)
     }))
     assert.ok(glyphs.every(Boolean),'action glyphs must be rendered inside their buttons')
     const columns=await page.locator('#aliases tr[data-alias]').evaluateAll(rows=>rows.map(r=>Array.from(r.cells,c=>c.getBoundingClientRect().x)))
     assert.ok(columns.every(c=>c.every((x,i)=>Math.abs(x-columns[0][i])<1)),'all sections share column positions')
     await page.screenshot({path:'ui-screenshots/'+engine+'-'+mode+'-'+width+'.png',fullPage:true,animations:'disabled'})
    }
    await page.setViewportSize({width:1280,height:900})
    await Promise.all([page.waitForResponse(r=>r.url().endsWith('/api/chat_aliases')),page.locator('#refresh').click()])
    await row('private').getByRole('button',{name:'Settings'}).locator('svg').waitFor()
    await page.locator('#add-alias').click()
    await page.locator('#alias-name').fill('draft')
    await page.locator('#alias-cancel').click()
    await row('private').getByRole('button',{name:'Settings'}).click()
    await page.getByText('64',{exact:true}).last().waitFor()
    const before=writes.length
    const confirmation=page.waitForEvent('dialog')
    await page.getByRole('button',{name:'Disable inbox',exact:true}).click()
    const prompt=await confirmation;assert.match(prompt.message(),/64/);await prompt.dismiss()
    assert.equal(writes.length,before)
    await page.locator('#settings-close').click()
    await row('private').getByRole('button',{name:'Test'}).click()
    await page.locator('#send-text').fill('draft')
    await page.locator('#send-cancel').click()
    await page.locator('[data-tab="bots"]').click()
    await page.locator('#add-bot').click()
    await page.locator('#bot-token').waitFor()
    assert.equal(await page.locator('#bot-token').getAttribute('type'),'password')
    await page.locator('#bot-cancel').click()
    await page.locator('[data-tab="activity"]').click()
    await page.getByText('Partial',{exact:true}).waitFor()
    await page.getByText('Send details',{exact:true}).click()
    await page.getByText(/send-fixture/).waitFor()
    assert.deepEqual(errors,[])
    await page.close()
   }
  }finally{await browser.close()}
 }
 assert.deepEqual(writes,[],'cancelled destructive action must not mutate')
 console.log('PASS grouped alias table, effective states, dialogs, cancellation, desktop/mobile light/dark')
}finally{await new Promise(r=>server.close(r))}
