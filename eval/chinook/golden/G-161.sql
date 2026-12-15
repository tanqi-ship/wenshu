SELECT
  COUNT(DISTINCT t1.invoice_id) AS invoice_line_order_count
FROM invoice_line AS t1
INNER JOIN invoice AS t2 ON t1.invoice_id = t2.invoice_id
WHERE t2.invoice_date >= '2021-01-01' AND t2.invoice_date < '2021-02-01'
