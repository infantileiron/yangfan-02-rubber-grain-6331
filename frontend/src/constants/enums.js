export const roles = { analyst: '分析员', reviewer: '复核员', viewer: '观察员' };
export const stages = { queued: '排队中', running: '计算中', succeeded: '已完成', failed: '失败' };
export const decisions = { approve: '签发', hold: '暂缓' };
export const invalidations = { changed: '复检后作废', pending_retest: '留待复测', superseded: '并发复检作废' };
export const inspectionDecisions = { '合格': '合格', '未通过': '未通过' };
export const auditActions = {
  dataset_imported: '导入数据',
  run_queued: '提交计算',
  run_succeeded: '完成计算',
  run_failed: '计算失败',
  run_invalidated: '复检作废',
  review_expired: '交接单过期',
  review_approve: '签发交接',
  review_hold: '暂缓交接',
  'reinspection_合格': '复检登记合格',
  'reinspection_未通过': '复检登记未通过',
};
