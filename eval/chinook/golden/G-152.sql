SELECT
  t5.artist_id AS artist_id,
  MAX(t5.name) AS name,
  t6.country AS country,
  SUM(t1.unit_price * t1.quantity) AS track_sales_amount
FROM invoice_line AS t1
INNER JOIN invoice AS t2 ON t1.invoice_id = t2.invoice_id
INNER JOIN track AS t3 ON t1.track_id = t3.track_id
INNER JOIN album AS t4 ON t3.album_id = t4.album_id
INNER JOIN artist AS t5 ON t4.artist_id = t5.artist_id
INNER JOIN customer AS t6 ON t2.customer_id = t6.customer_id
WHERE t2.invoice_date >= '2021-01-01' AND t2.invoice_date < '2021-02-01'
GROUP BY t5.artist_id, t6.country
