/**
 * Prices a subscription order. The Pi coding-worker sample writes unit tests for this module.
 */
export const plans = Object.freeze({
  starter: { monthly: 12, includedSeats: 3 },
  team: { monthly: 49, includedSeats: 10 },
  business: { monthly: 199, includedSeats: 50 },
});

const extraSeatPrice = 4;
const coupons = Object.freeze({ WELCOME10: 0.1, ANNUAL20: 0.2 });

/** Returns the order total in cents for a plan, a seat count, and an optional coupon code. */
export function quote({ plan, seats, coupon } = {}) {
  const selected = plans[plan];
  if (!selected) throw new TypeError(`Unknown plan: ${plan}`);
  if (!Number.isInteger(seats) || seats < 1) throw new RangeError("seats must be a positive integer");

  const extraSeats = Math.max(0, seats - selected.includedSeats);
  const subtotal = (selected.monthly + extraSeats * extraSeatPrice) * 100;
  if (coupon === undefined) return subtotal;

  const discount = coupons[coupon.trim().toUpperCase()];
  if (discount === undefined) throw new RangeError(`Unknown coupon: ${coupon}`);
  return Math.round(subtotal * (1 - discount));
}
