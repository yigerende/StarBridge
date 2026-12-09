const assert=require('node:assert/strict');
const {installWorker,installAccess}=require('../services/gpt-register/integration/service-controls');
(async()=>{
 let open=true,closedAt=null,starts=0,cancelled=0,retired=false;
 const db={one:async(sql)=>sql.includes('platform_run_cleanup')?(retired?{yes:1}:null):{enabled:open,last_closed_at:closedAt},settings:async()=>({worker_enabled:true})};
 const manager={start:async()=>++starts,resume:async()=>++starts,activeRuns:()=>[{state:{runId:'synthetic',createdAt:'2026-01-01T00:00:00Z'}}],load:()=>({createdAt:'2026-01-01T00:00:00Z'}),cancel:async()=>{cancelled++}};
 installWorker(db,manager);
 await manager.start({}, {runId:'first'});assert.equal(starts,1);
 open=false;await assert.rejects(manager.start({}, {runId:'closed'}));assert.equal((await db.settings()).worker_enabled,false);
 closedAt='2026-12-09T00:00:00Z';open=true;await new Promise(resolve=>setTimeout(resolve,1150));assert.ok(cancelled>0);await assert.rejects(manager.resume('synthetic'));
 let hook;installAccess({addHook:(_,fn)=>hook=fn},db);open=false;await assert.rejects(hook({method:'POST',url:'/api/v1/tasks'}));await hook({method:'GET',url:'/api/v1/tasks'});
 console.log('Registration service start/resume/active-run/access checks passed');
})().catch(e=>{console.error(e);process.exitCode=1});
