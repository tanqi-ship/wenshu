SELECT
  CAST(DATE_TRUNC('MONTH', t1.invoice_date) AS DATE) AS period,
  t2.country AS country,
  SUM(t1.total) AS sales_amount
FROM invoice AS t1
INNER JOIN customer AS t2
  ON t1.customer_id = t2.customer_id
WHERE
  t1.invoice_date >= '2023-01-01'
  AND t1.invoice_date < '2024-01-01'
GROUP BY
  CAST(DATE_TRUNC('MONTH', t1.invoice_date) AS DATE),
  t2.country
ORDER BY
  CAST(DATE_TRUNC('MONTH', t1.invoice_date) AS DATE),
  t2.country ASC NULLS FIRST
