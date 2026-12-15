SELECT
  CAST(DATE_TRUNC('MONTH', t1.invoice_date) AS DATE) AS period,
  SUM(t1.total) AS sales_amount
FROM invoice AS t1
WHERE
  t1.invoice_date >= '2023-01-01'
  AND t1.invoice_date < '2024-01-01'
GROUP BY
  CAST(DATE_TRUNC('MONTH', t1.invoice_date) AS DATE)
ORDER BY
  CAST(DATE_TRUNC('MONTH', t1.invoice_date) AS DATE)
