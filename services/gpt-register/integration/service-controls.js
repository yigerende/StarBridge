"use strict";
const { fail } = require('../src/platform/security');
async function enabled(db) {
  const row = await db.one("SELECT enabled FROM service_controls WHERE business='registration'");
  return row?.enabled === true;
}
async function admission(q) {
  const result = await q.query("SELECT enabled FROM service_controls WHERE business='registration' FOR SHARE");
  fail(result.rows[0]?.enabled === true, '注册业务已关闭，暂不接受提交', 503);
}
function installWorker(db, manager) {
  let cancelling = false;
  const timer = setInterval(async () => {
    if (cancelling) return;
    cancelling = true;
    try {
      const control = await db.one("SELECT enabled,last_closed_at FROM service_controls WHERE business='registration'");
      const open = control?.enabled === true;
      for (const run of manager.activeRuns()) {
        const id = run.state.runId;
        if (!open || control.last_closed_at && Date.parse(run.state.createdAt) <= Date.parse(control.last_closed_at) || await db.one('SELECT 1 FROM platform_run_cleanup WHERE run_id=$1',[id])) {
          await manager.cancel(id, '业务已关闭，停止执行');
        }
      }
    } catch { /* A failed check is retried on the next tick. */ }
    finally { cancelling = false; }
  },1000);
  timer.unref();
  const settings = db.settings.bind(db);
  db.settings = async (...args) => {
    const value = await settings(...args);
    return await enabled(db) ? value : { ...value, worker_enabled: false, accepting_orders: false };
  };
  for (const operation of ['start', 'resume']) {
    const original = manager[operation].bind(manager);
    manager[operation] = async (...args) => {
      fail(await enabled(db), '注册业务已关闭', 503);
      const id = typeof args[0] === 'string' ? args[0] : args[1]?.runId;
      if (operation === 'resume' && id) {
        const control = await db.one("SELECT last_closed_at FROM service_controls WHERE business='registration'");
        const state = manager.load(id);
        fail(!control.last_closed_at || Date.parse(state.createdAt) > Date.parse(control.last_closed_at), '该任务已停止，请新建任务',409);
      }
      if (id) fail(!(await db.one("SELECT 1 FROM platform_run_cleanup WHERE run_id=$1",[id])), '该任务已结束', 409);
      return original(...args);
    };
  }
}
function installAccess(app, db) {
  app.addHook('preHandler', async r => {
    if (!['POST','PUT','PATCH'].includes(r.method)) return;
    const path = new URL(r.url, 'http://local').pathname;
    if (/\/(registration-orders|runs|tasks|start|resume|retry|run)$/.test(path)) {
      fail(await enabled(db), '注册业务已关闭，暂不接受提交', 503);
    }
  });
}
module.exports = { enabled, admission, installWorker, installAccess };
