SELECT
  CAST(DATE_TRUNC('MONTH', t2.invoice_date) AS DATE) AS period,
  SUM(t1.unit_price * t1.quantity) AS track_sales_amount
FROM invoice_line AS t1
INNER JOIN invoice AS t2 ON t1.invoice_id = t2.invoice_id
WHERE t2.invoice_date >= '2021-01-01' AND t2.invoice_date < '2021-04-01'
GROUP BY CAST(DATE_TRUNC('MONTH', t2.invoice_date) AS DATE)
ORDER BY CAST(DATE_TRUNC('MONTH', t2.invoice_date) AS DATE)
