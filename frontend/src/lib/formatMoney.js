/** Format an amount in the tenant's currency (defaults to INR). Use this instead of hard-coded $ or ₹. */
export function formatMoney(value, currency = 'INR') {
  const n = Number(value);
  const amount = Number.isFinite(n) ? n : 0;
  try {
    return new Intl.NumberFormat(undefined, { style: 'currency', currency: currency || 'INR', maximumFractionDigits: 0 }).format(amount);
  } catch (e) {
    return `${currency || ''} ${amount.toLocaleString()}`.trim();
  }
}
