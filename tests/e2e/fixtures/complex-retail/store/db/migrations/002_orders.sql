CREATE TABLE orders (
  id          bigserial PRIMARY KEY,
  sku         text NOT NULL REFERENCES products (sku),
  quantity    integer NOT NULL CHECK (quantity > 0),
  status      text NOT NULL DEFAULT 'pending'
              CHECK (status IN ('pending', 'paid', 'shipped', 'delivered', 'refunded')),
  created_at  timestamptz NOT NULL DEFAULT now()
);
