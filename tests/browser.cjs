const {chromium} = require('playwright');
const {AxeBuilder} = require('@axe-core/playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
fs.mkdirSync('test-results', {recursive:true});
(async()=>{
 const browser = await chromium.launch({headless:true});
 const context = await browser.newContext({viewport:{width:1440,height:1000}}); const page = await context.newPage();
 const errors=[]; page.on('pageerror',e=>errors.push(e.message));
 const today=new Date().toLocaleDateString('en-CA');
 const person={id:'p1',name:"O'Neil <script>alert(1)</script>",displayName:"O'Neil <script>alert(1)</script>",employeeId:'E1',department:'Engineering',role:'Developer',totalAttendance:7,lastSeen:today,image:''};
 const records=Array.from({length:20},(_,i)=>({id:`r${i}`,name:person.name,displayName:i ? 'Sarah Chen' : person.name,date:today,time:'09:00:00',department:'Engineering',role:'Developer',confidence:0,status:'On Time',method:'Manual check-in'}));
 const summary={totalRegistered:12,presentToday:9,lateToday:2,attendanceRate:75,onTimeRate:78,peakHour:'09:00'};
 const settings={organization_name:'Acme Studio',office_start_time:'09:00',late_grace_minutes:0,cooldown_seconds:0,confidence_threshold:.55,sound_effects_enabled:false,speech_announcement_enabled:false};
 const requests=[];
 await page.route('https://cdn.jsdelivr.net/**', route=>route.fulfill({contentType:'application/javascript',body:`window.supabase={createClient:()=>({auth:{getSession:async()=>({data:{session:{access_token:'test-token'}}}),onAuthStateChange:()=>{},signOut:async()=>{}}})}` }));
 await page.route('https://fonts.googleapis.com/**',r=>r.fulfill({body:''}));
 await page.route('**/api/**', async route=>{
  const url=new URL(route.request().url());requests.push({path:url.pathname,query:url.search,auth:route.request().headers().authorization});
  let data;
  if(url.pathname==='/api/supabase-config')data={url:'https://example.test',publishableKey:'test'};
  else if(url.pathname==='/api/persons')data=[person];
  else if(url.pathname==='/api/settings')data=route.request().method()==='POST'?{settings,success:true}:settings;
  else if(url.pathname==='/api/analytics')data={summary,recentLogs:records.slice(0,10),hourly:[{hour:'09:00',count:9}],departmentBreakdown:[{department:'Engineering',count:12}]};
  else if(url.pathname==='/api/attendance/export')return route.fulfill({body:'Name,Date\nSarah,2026-12-03',contentType:'text/csv'});
  else if(url.pathname==='/api/attendance/mark') data={success:true,message:'Recorded'};
  else if(url.pathname==='/api/attendance'){const offset=Number(url.searchParams.get('offset')||0);data={total:20,records:records.slice(offset,offset+15)};}
  else data={};
  await route.fulfill({json:data});
 });
 await page.goto('http://127.0.0.1:8000');
 await page.waitForSelector('#appShell:not([hidden])');
 await page.waitForFunction(()=>document.querySelector('#dashPresent').textContent==='9');
 assert.equal(await page.locator('#pageTitle').innerText(),'Dashboard');
 assert.equal(await page.locator('#webcamVideo').evaluate(v=>v.srcObject),null);
 await page.screenshot({path:'test-results/desktop-dashboard.png',fullPage:true});
 const checks=[];
 for(const width of [1440,390]) {
  await page.setViewportSize({width,height:900});
  for(const view of ['dashboard','scanner','logs','roster','analytics','reports','settings']) {
   if(width<768)await page.click('#btnMobileMenu');
   await page.click(`[data-view="${view}"]`);
   await page.waitForTimeout(60);
   const overflow=await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth);
   const axe=await new AxeBuilder({page}).withTags(['wcag2a','wcag2aa','wcag21aa']).analyze();
   checks.push({width,view,overflow,violations:axe.violations.map(v=>({id:v.id,nodes:v.nodes.map(n=>n.target)}))});
   if(width===390) await page.screenshot({path:`test-results/mobile-${view}.png`,fullPage:true});
  }
 }
 await page.setViewportSize({width:1440,height:1000});
 await page.click('[data-view="logs"]');
 await page.click('#btnNextPage');
 await page.waitForFunction(()=>document.querySelector('#tableCountSummary').textContent==='Showing 16-20 of 20 records');
 await page.fill('#logDateFilter','2026-12-03');
 await page.waitForTimeout(150);
 assert(requests.some(r=>r.query.includes('date_filter=2026-12-03')));
 assert.equal(await page.locator('#btnPrevPage').isDisabled(),true);
 const download=page.waitForEvent('download');await page.click('#btnExportCSV');await download;
 assert(requests.find(r=>r.path==='/api/attendance/export').auth==='Bearer test-token');
 await page.click('[data-view="roster"]');
 assert.equal(await page.locator('#rosterGrid script').count(),0);
 await page.click('[data-action="markSingleAttendance"]');
 await page.click('#btnOpenEnrollModal');
 assert(await page.locator('#enrollUploadArea').isVisible());
 await page.keyboard.press('Escape');assert(!await page.locator('#modalEnroll').isVisible());
 await page.click('[data-view="settings"]');
 assert.equal(await page.inputValue('#settingGracePeriod'),'0');
 await page.click('#btnSaveSettings');
 await page.click('#btnToggleTheme');
 await page.waitForTimeout(300);
 const light=await new AxeBuilder({page}).withTags(['wcag2a','wcag2aa','wcag21aa']).analyze();
 checks.push({view:'settings-light',violations:light.violations.map(v=>({id:v.id,nodes:v.nodes.map(n=>n.target)}))});
 fs.writeFileSync('test-results/browser-results.json',JSON.stringify({checks,errors},null,2));
 console.log(JSON.stringify({checks,errors},null,2));
 assert.deepEqual(errors, []);
 assert(checks.every(check => !check.overflow && check.violations.length === 0), 'Browser layout or accessibility check failed');
 await browser.close();
})().catch(e=>{console.error(e);process.exit(1)});
