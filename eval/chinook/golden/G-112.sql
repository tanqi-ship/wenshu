SELECT
  SUM(t1.total) / NULLIF(COUNT(t1.invoice_id), 0) AS average_order_amount
FROM invoice AS t1
WHERE
  t1.invoice_date >= '2020-01-01'
  AND t1.invoice_date < '2020-02-01'
