SELECT
  SUM(
    CASE
      WHEN t1.invoice_date >= '2024-12-30' AND t1.invoice_date < '2024-12-31'
      THEN t1.total
      ELSE 0
    END
  ) AS cur_balance,
  SUM(
    CASE
      WHEN t1.invoice_date >= '2024-12-29' AND t1.invoice_date < '2024-12-30'
      THEN t1.total
      ELSE 0
    END
  ) AS base_balance,
  SUM(
    CASE
      WHEN t1.invoice_date >= '2024-12-30' AND t1.invoice_date < '2024-12-31'
      THEN t1.total
      ELSE 0
    END
  ) - SUM(
    CASE
      WHEN t1.invoice_date >= '2024-12-29' AND t1.invoice_date < '2024-12-30'
      THEN t1.total
      ELSE 0
    END
  ) AS delta
FROM invoice AS t1
WHERE
  t1.invoice_date >= '2024-12-30'
  AND t1.invoice_date < '2024-12-31'
  OR t1.invoice_date >= '2024-12-29'
  AND t1.invoice_date < '2024-12-30'
