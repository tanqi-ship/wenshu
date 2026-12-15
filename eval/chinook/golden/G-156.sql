SELECT
  t4.genre_id AS genre_id,
  MAX(t4.name) AS name,
  COUNT(DISTINCT t1.invoice_id) AS invoice_line_order_count
FROM invoice_line AS t1
INNER JOIN invoice AS t2 ON t1.invoice_id = t2.invoice_id
INNER JOIN track AS t3 ON t1.track_id = t3.track_id
INNER JOIN genre AS t4 ON t3.genre_id = t4.genre_id
WHERE t2.invoice_date >= '2021-01-01' AND t2.invoice_date < '2021-02-01'
GROUP BY t4.genre_id
