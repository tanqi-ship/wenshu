-- 可执行演示域的 SQLite 投影：表与列顺序对齐 app/engine/semantic/bank_mini.py。
-- PostgreSQL 全量 schema（含刻意埋的 D-01~D-09 缺陷）在 bank_fixture.sql；
-- 本文件只带能端到端跑通的演示数据：16 行明细 + 6 行机构 + 3 个月报表 + 1 张混口径陷阱表。
-- 金额单位：元。
CREATE TABLE qa_loan_acc_detail (
    etl_dt TEXT NOT NULL, org_no TEXT NOT NULL, org_nm TEXT NOT NULL,
    accounting_org_no TEXT, prd_no TEXT NOT NULL, prd_nm TEXT NOT NULL,
    fiv_lev_cla_flag TEXT NOT NULL, current_balnc_cny REAL NOT NULL, ecl_final REAL NOT NULL
);
INSERT INTO qa_loan_acc_detail VALUES
 ('2026-01-31','B001','渝北支行','B001','LP01','个人住房贷款','10',8000000,40000),
 ('2026-01-31','B001','渝北支行','B001','LP03','小微企业贷款','30',3000000,900000),
 ('2026-01-31','B002','江北支行','B002','LP05','流动资金贷款','20',5000000,150000),
 ('2026-01-31','B002','江北支行','B002','LP07','消费贷款','40',1200000,540000),
 ('2026-01-31','B001','渝北支行',NULL,'LP01','个人住房贷款','10',2000000,10000),
 ('2026-02-28','B001','渝北支行','B001','LP01','个人住房贷款','10',7950000,39750),
 ('2026-02-28','B001','渝北支行','B001','LP03','小微企业贷款','40',2950000,1180000),
 ('2026-02-28','B002','江北支行','B002','LP05','流动资金贷款','10',5000000,150000),
 ('2026-02-28','B002','江北支行','B002','LP07','消费贷款','50',1150000,575000),
 ('2026-02-28','B001','渝北支行',NULL,'LP01','个人住房贷款','10',1980000,9900),
 ('2026-04-30','B001','渝北支行','B001','LP01','个人住房贷款','10',7850000,39250),
 ('2026-04-30','B001','渝北支行','B001','LP03','小微企业贷款','50',2850000,1425000),
 ('2026-04-30','B002','江北支行','B002','LP05','流动资金贷款','20',4950000,247500),
 ('2026-04-30','B002','江北支行','B002','LP07','消费贷款','30',1100000,330000),
 ('2026-04-30','B001','渝北支行',NULL,'LP01','个人住房贷款','10',1960000,9800),
 ('2026-04-30','B002','江北支行','O003','LP03','小微企业贷款','40',1500000,600000);

-- 机构维表：上级机构维度的 JOIN 目标，也是 many_to_one 关系的唯一键证据。
CREATE TABLE dim_org (
    org_no TEXT NOT NULL PRIMARY KEY, org_nm TEXT, parent_org_no TEXT,
    org_level INTEGER, org_type TEXT
);
INSERT INTO dim_org VALUES
 ('H000','总行',             NULL,   1, 'financial'),
 ('B001','渝北支行',         'H000', 3, 'financial'),
 ('B002','江北支行',         'H000', 3, 'financial'),
 ('O001','渝北龙溪分理处',   'B001', 4, 'customer'),
 ('O002','渝北回兴储蓄所',   'B001', 4, 'customer'),
 ('O003','江北观音桥营业部', 'B002', 4, 'customer');

-- 报表表家族：固定粒度单月报表与多月 UNION ALL 的执行来源；
-- 数值与 bank_fixture.sql 的 202604/202605/202606 标准口径一致。
CREATE TABLE rpt_npl_by_product_202604 (
    stat_month TEXT NOT NULL, prd_no TEXT NOT NULL, prd_nm TEXT,
    npl_balance REAL, npl_rate REAL, PRIMARY KEY (stat_month, prd_no)
);
INSERT INTO rpt_npl_by_product_202604 VALUES
 ('202604','LP01','个人住房贷款',       0.00, 0.000000),
 ('202604','LP03','小微企业贷款', 2850000.00, 0.140700),
 ('202604','LP05','流动资金贷款', 4950000.00, 0.000000),
 ('202604','LP07','消费贷款',     1100000.00, 0.300000);

CREATE TABLE rpt_npl_by_product_202605 (
    stat_month TEXT NOT NULL, prd_no TEXT NOT NULL, prd_nm TEXT,
    npl_balance REAL, npl_rate REAL, PRIMARY KEY (stat_month, prd_no)
);
INSERT INTO rpt_npl_by_product_202605 VALUES
 ('202605','LP01','个人住房贷款',       0.00, 0.000000),
 ('202605','LP03','小微企业贷款', 2900000.00, 0.145000),
 ('202605','LP05','流动资金贷款', 4900000.00, 0.000000),
 ('202605','LP07','消费贷款',     1080000.00, 0.310000);

CREATE TABLE rpt_npl_by_product_202606 (
    stat_month TEXT NOT NULL, prd_no TEXT NOT NULL, prd_nm TEXT,
    npl_balance REAL, npl_rate REAL, PRIMARY KEY (stat_month, prd_no)
);
INSERT INTO rpt_npl_by_product_202606 VALUES
 ('202606','LP01','个人住房贷款',       0.00, 0.000000),
 ('202606','LP03','小微企业贷款', 2950000.00, 0.150000),
 ('202606','LP05','流动资金贷款', 4850000.00, 0.000000),
 ('202606','LP07','消费贷款',     1060000.00, 0.320000);

-- 混口径陷阱表（D-04）：npl_rate 按逾期天数算，不是五级分类。
-- 物理目录登记它，语义层刻意不引用；用来证明同名不同义不会靠猜。
CREATE TABLE rpt_npl_by_overdue_202604 (
    stat_month TEXT NOT NULL, prd_no TEXT NOT NULL, prd_nm TEXT,
    npl_balance REAL, npl_rate REAL, PRIMARY KEY (stat_month, prd_no)
);
INSERT INTO rpt_npl_by_overdue_202604 VALUES
 ('202604','LP01','个人住房贷款',       0.00, 0.000000),
 ('202604','LP03','小微企业贷款', 2600000.00, 0.128300),
 ('202604','LP05','流动资金贷款', 4700000.00, 0.000000),
 ('202604','LP07','消费贷款',     1050000.00, 0.286400);
