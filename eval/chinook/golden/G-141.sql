SELECT
  t3.employee_id AS employee_id,
  MAX(t3.last_name) AS last_name,
  SUM(
    CASE
      WHEN t1.invoice_date >= '2023-01-01' AND t1.invoice_date < '2024-01-01'
      THEN t1.total
      ELSE 0
    END
  ) AS cur_balance,
  SUM(
    CASE
      WHEN t1.invoice_date >= '2022-01-01' AND t1.invoice_date < '2023-01-01'
      THEN t1.total
      ELSE 0
    END
  ) AS base_balance,
  SUM(
    CASE
      WHEN t1.invoice_date >= '2023-01-01' AND t1.invoice_date < '2024-01-01'
      THEN t1.total
      ELSE 0
    END
  ) - SUM(
    CASE
      WHEN t1.invoice_date >= '2022-01-01' AND t1.invoice_date < '2023-01-01'
      THEN t1.total
      ELSE 0
    END
  ) AS delta
FROM invoice AS t1
INNER JOIN customer AS t2
  ON t1.customer_id = t2.customer_id
LEFT JOIN employee AS t3
  ON t2.support_rep_id = t3.employee_id
WHERE
  t1.invoice_date >= '2023-01-01'
  AND t1.invoice_date < '2024-01-01'
  OR t1.invoice_date >= '2022-01-01'
  AND t1.invoice_date < '2023-01-01'
GROUP BY
  t3.employee_id
ORDER BY
  t3.employee_id ASC NULLS FIRST
