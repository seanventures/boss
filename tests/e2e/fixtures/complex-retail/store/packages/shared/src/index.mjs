// Shared by the API and the storefront: how a price in cents reads to a shopper.
export function formatPrice(cents, currency = "USD") {
  const amount = Number(cents) / 100;
  if (!Number.isFinite(amount)) throw new TypeError("price must be a number of cents");
  return new Intl.NumberFormat("en-US", { style: "currency", currency }).format(amount);
}

export const PRODUCT_FIELDS = ["sku", "name", "price_cents", "stock"];
