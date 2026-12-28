import { PRODUCT_FIELDS } from "@lumen/shared";

export const dynamic = "force-dynamic";

async function products() {
  const base = process.env.LUMEN_API_URL || "http://127.0.0.1:4100";
  const res = await fetch(`${base}/api/products`, { cache: "no-store" });
  if (!res.ok) throw new Error(`the API answered ${res.status}`);
  return (await res.json()).products;
}

export default async function Home() {
  let list = null;
  try {
    list = await products();
  } catch {
    list = null;
  }
  return (
    <main>
      <h1>Lumen Market</h1>
      {list === null ? (
        <p role="alert">Products are unavailable right now.</p>
      ) : (
        <ul data-fields={PRODUCT_FIELDS.join(",")}>
          {list.map((p) => (
            <li key={p.sku} data-sku={p.sku}>
              {p.name} <span>{p.price}</span>
            </li>
          ))}
        </ul>
      )}
    </main>
  );
}
