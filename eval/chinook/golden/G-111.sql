SELECT
  SUM(t1.total) AS sales_amount
FROM invoice AS t1
WHERE
  t1.invoice_date >= '2025-12-22'
  AND t1.invoice_date < '2025-12-23'
