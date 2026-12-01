import LRU from "lru-cache";

/** Caches price quotes by SKU so repeated lookups skip the pricing service. */
export function createQuoteCache({ max = 100, maxAgeMs = 60_000 } = {}) {
  const cache = new LRU({ max, maxAge: maxAgeMs });
  return {
    get: (sku) => cache.get(sku),
    set: (sku, quote) => {
      cache.set(sku, quote);
    },
    invalidate: (sku) => {
      cache.del(sku);
    },
    clear: () => {
      cache.reset();
    },
    size: () => cache.itemCount,
  };
}
