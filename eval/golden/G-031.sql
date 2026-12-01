-- G-031 黄金 SQL：单时点全局 Top 2 + **行级权限**（可见 B001/B002）
--
-- ★ 这条是**手写**的，不是引擎产出的。
--
-- 形状：month_end_global_topn
--   SELECT <维度编号>, MAX(<名称>), <指标表达式> AS <指标 code>
--   FROM <来源表> AS t1
--   WHERE t1.etl_dt = '<月末>' AND t1.org_no IN (<可见值>)
--   GROUP BY <维度编号>
--   ORDER BY <指标 code> DESC, <维度编号> ASC
--   LIMIT <N>
--
-- 与 G-010（每月 Top N）的根本区别：**这里没有窗口函数**。
-- 只有一个统计时点，"前 N"就是排序后截断；套上 PARTITION BY 反而会把
-- 一个时点当成多组，或让输出多出一列排名号。两种形状共用 top_n 字段，
-- 由 top_n_grain 是否为空区分，不靠时间粒度倒推（见 ADR-0024）。
--
-- 钉住四件事：
--
--   ① **行权限排在排名之前。** 权限条件 AND 在明细的 WHERE 上，先缩小可见
--      主体，再聚合、再截断。写成"取全行前 2 再由上层丢弃无权行"会得到
--      少于 2 行、甚至 0 行的结果，而留下的每一行数字都看着正常。
--
--   ② **时间仍是精确等值**，不是 BETWEEN。单时点全局排名一旦被放到区间上，
--      SUM 会把多个月末快照加成一个数；这里连区间都不接受（TOPN_TIME_UNSUPPORTED）。
--
--   ③ **ORDER BY 的指标列用本层输出别名且不带表前缀。** `t1.loan_balance`
--      不是物理列，会被 L4 的名字目录判成 UNKNOWN_COLUMN；而只写编号升序
--      又不构成"取最大 N 个"，L4 报 TOPN_MISSING_ORDER。
--      并列由维度编号 ASC 打破，保证同样输入只有一份输出。
--
--   ④ 名称只做 MAX，绝不进 GROUP BY（R-NAME-001）。
--
-- 对应语义层：bank_mini.py 的 loan_balance / product
-- 对应规则：C-12（Top N 必须在 SQL 层生效）、C-11（名称不入 GROUP BY）、ADR-0004（权限做输入）

SELECT
  t1.prd_no AS prd_no,
  MAX(t1.prd_nm) AS prd_nm,
  SUM(t1.current_balnc_cny) AS loan_balance
FROM qa_loan_acc_detail AS t1
WHERE
  t1.etl_dt = '2026-04-30' AND t1.org_no IN ('B001', 'B002')
GROUP BY
  t1.prd_no
ORDER BY
  loan_balance DESC,
  t1.prd_no ASC
LIMIT 2
