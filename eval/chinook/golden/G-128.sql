SELECT
  t2.country AS country,
  SUM(t1.total) AS sales_amount
FROM invoice AS t1
INNER JOIN customer AS t2
  ON t1.customer_id = t2.customer_id
WHERE
  t1.invoice_date >= '2021-01-01'
  AND t1.invoice_date < '2026-01-01'
  AND t2.country = 'USA'
GROUP BY
  t2.country
ORDER BY
  sales_amount DESC NULLS LAST,
  t2.country ASC NULLS FIRST
LIMIT 5
