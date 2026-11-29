const {chromium}=require('playwright');
const fs=require('node:fs');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({headless:true,channel:'chrome'});
 try{
  const page=await browser.newPage({viewport:{width:390,height:844}});
  await page.setContent('<style>body{background:#10151c;color:white;font:14px Arial;margin:15px}</style><h2>Live clinch/elimination scenarios</h2><div id="playoffScenarios"></div>');
  await page.addStyleTag({content:fs.readFileSync('dashboard_mobile.css','utf8')});
  await page.evaluate(()=>{
   window.D={playoff_scenarios:{week:13,note:'Guaranteed scenarios; live leads are provisional.',matchups:[['Alpha','Beta'],['Gamma','Delta']],already:[],teams:[{team:'Delta',kind:'clinch',conditions:[[1,4]]},{team:'Alpha',kind:'clinch',conditions:[[1,4],[7,1]]},{team:'Beta',kind:'eliminate',conditions:[[1,7]]}]}};
   window.teamAbbrev=name=>name;
   window.fetch=async()=>({ok:true,json:async()=>({matchups:[['Beta','Alpha'],['Gamma','Delta']],snaps:[[1800000000,[[10,20,50],[10,15,50]]]]})});
  });
  await page.addScriptTag({path:'playoff_scenarios.js'});

  assert.equal(await page.locator('.scenario-team').count(),3);
  assert.equal(await page.locator('.scenario-live').count(),0);
  assert.equal(await page.locator('.scenario-list').first().locator('li').first().textContent(),'Delta win + Alpha win');
  assert((await page.locator('.scenario-team.eliminate').textContent()).includes('Beta loss'));
  assert((await page.locator('.scenario-team.clinch').nth(1).textContent()).includes('Regardless of Alpha'));
  assert(!(await page.locator('.scenario-list').allTextContents()).join(' ').includes('tie'));
  for(const width of [320,390,1440]){await page.setViewportSize({width,height:900});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));}
  console.log('PASS scenarios: OR/+ clauses, explicit affected-team losses, irrelevant-result labels, no tie alternatives or live indicators, and 320/390/1440px layout');
 }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
