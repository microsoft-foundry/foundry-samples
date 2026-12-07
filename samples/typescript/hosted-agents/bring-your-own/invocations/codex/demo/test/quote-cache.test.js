import assert from "node:assert/strict";
import test from "node:test";
import { createQuoteCache } from "../src/quote-cache.js";

test("returns cached quotes", () => {
  const cache = createQuoteCache();
  cache.set("sku-1", { price: 10 });
  assert.deepEqual(cache.get("sku-1"), { price: 10 });
  assert.equal(cache.get("sku-2"), undefined);
});

test("evicts the least recently used quote", () => {
  const cache = createQuoteCache({ max: 2 });
  cache.set("a", 1);
  cache.set("b", 2);
  cache.get("a");
  cache.set("c", 3);
  assert.equal(cache.get("b"), undefined);
  assert.equal(cache.get("a"), 1);
  assert.equal(cache.size(), 2);
});

test("invalidates and clears quotes", () => {
  const cache = createQuoteCache();
  cache.set("a", 1);
  cache.set("b", 2);
  cache.invalidate("a");
  assert.equal(cache.get("a"), undefined);
  assert.equal(cache.size(), 1);
  cache.clear();
  assert.equal(cache.size(), 0);
});
