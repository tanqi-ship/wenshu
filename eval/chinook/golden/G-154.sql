SELECT
  t4.genre_id AS genre_id,
  MAX(t4.name) AS name,
  SUM(CASE WHEN t2.invoice_date >= '2021-02-01' AND t2.invoice_date < '2021-03-01' THEN t1.unit_price * t1.quantity ELSE 0 END) AS cur_balance,
  SUM(CASE WHEN t2.invoice_date >= '2021-01-01' AND t2.invoice_date < '2021-02-01' THEN t1.unit_price * t1.quantity ELSE 0 END) AS base_balance,
  SUM(CASE WHEN t2.invoice_date >= '2021-02-01' AND t2.invoice_date < '2021-03-01' THEN t1.unit_price * t1.quantity ELSE 0 END) - SUM(CASE WHEN t2.invoice_date >= '2021-01-01' AND t2.invoice_date < '2021-02-01' THEN t1.unit_price * t1.quantity ELSE 0 END) AS delta
FROM invoice_line AS t1
INNER JOIN invoice AS t2 ON t1.invoice_id = t2.invoice_id
INNER JOIN track AS t3 ON t1.track_id = t3.track_id
INNER JOIN genre AS t4 ON t3.genre_id = t4.genre_id
WHERE t2.invoice_date >= '2021-02-01' AND t2.invoice_date < '2021-03-01' OR t2.invoice_date >= '2021-01-01' AND t2.invoice_date < '2021-02-01'
GROUP BY t4.genre_id
ORDER BY t4.genre_id ASC NULLS FIRST
