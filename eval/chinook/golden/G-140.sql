SELECT
  t3.employee_id AS employee_id,
  MAX(t3.last_name) AS last_name,
  SUM(t1.total) AS sales_amount
FROM invoice AS t1
INNER JOIN customer AS t2
  ON t1.customer_id = t2.customer_id
LEFT JOIN employee AS t3
  ON t2.support_rep_id = t3.employee_id
WHERE
  t1.invoice_date >= '2021-01-01'
  AND t1.invoice_date < '2026-01-01'
GROUP BY
  t3.employee_id
ORDER BY
  sales_amount DESC NULLS LAST,
  t3.employee_id ASC NULLS FIRST
LIMIT 3
