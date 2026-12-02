CREATE TABLE customers (id serial PRIMARY KEY, name text NOT NULL, email text);
COMMENT ON TABLE customers IS 'People who buy things';
CREATE TABLE orders (id serial PRIMARY KEY, customer_id int NOT NULL REFERENCES customers(id), total numeric(10,2));
CREATE TABLE order_items (id serial PRIMARY KEY, order_id int, sku text);
CREATE VIEW order_totals AS SELECT customer_id, sum(total) AS spent FROM orders GROUP BY customer_id;
INSERT INTO customers(name, email) VALUES ('Ada', 'ada@example.com'), ('Linus', 'linus@example.com');
INSERT INTO orders(customer_id, total) VALUES (1, 10.50), (1, 20.00), (2, 5.25);

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE ROLE reader LOGIN PASSWORD 'reader_pw';
GRANT CONNECT ON DATABASE shop TO reader;
GRANT USAGE ON SCHEMA public TO reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO reader;

CREATE ROLE writer LOGIN PASSWORD 'writer_pw';
GRANT CONNECT ON DATABASE shop TO writer;
GRANT USAGE ON SCHEMA public TO writer;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO writer;
