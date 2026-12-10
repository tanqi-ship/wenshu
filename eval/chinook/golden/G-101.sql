SELECT
  SUM(t1.total) AS sales_amount
FROM invoice AS t1
WHERE
  t1.invoice_date >= '2021-01-01'
  AND t1.invoice_date < '2026-01-01'
