import { beforeEach, describe, expect, it, vi } from "vitest";

const client = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("@/lib/api-client", () => ({ apiClient: client }));

import { paymentsApi } from "../payments-api";

/**
 * What the browser is allowed to say to the payments API. The backend
 * decides every amount, every status and every outcome; the browser's
 * part is to name a project, hand over what Razorpay's Checkout gave it,
 * and ask. So the only things in a request body are: nothing, the
 * Razorpay triple, or an admin's note — never an amount, a currency, a
 * status, or a "paid" flag.
 */

beforeEach(() => {
  vi.resetAllMocks();
  client.get.mockResolvedValue({});
  client.post.mockResolvedValue({});
});

const TRIPLE = {
  razorpay_order_id: "order_X",
  razorpay_payment_id: "pay_X",
  razorpay_signature: "signature_X",
};

describe("paymentsApi — what a request body may carry", () => {
  it.each([
    ["creating the advance order", () => paymentsApi.createAdvanceOrder("b1"), "/api/payments/bookings/b1/advance/order/"],
    ["creating the final order", () => paymentsApi.createFinalOrder("b1"), "/api/payments/bookings/b1/final/order/"],
    ["asking the backend to check with Razorpay", () => paymentsApi.refreshBooking("b1"), "/api/payments/bookings/b1/refresh/"],
    ["an admin's check against Razorpay", () => paymentsApi.adminReconcilePayment("p1"), "/api/payments/admin/payments/p1/reconcile/"],
  ])("sends nothing at all when %s — no amount, no currency, no status", async (_name, call, url) => {
    await call();
    expect(client.post).toHaveBeenCalledTimes(1);
    expect(client.post).toHaveBeenCalledWith(url, {});
  });

  it.each([
    ["advance", () => paymentsApi.verifyAdvancePayment("b1", TRIPLE), "/api/payments/bookings/b1/advance/verify/"],
    ["final", () => paymentsApi.verifyFinalPayment("b1", TRIPLE), "/api/payments/bookings/b1/final/verify/"],
  ])("sends the %s verification exactly the three values Checkout gave it", async (_phase, call, url) => {
    await call();
    expect(client.post).toHaveBeenCalledTimes(1);
    const [calledUrl, body] = client.post.mock.calls[0];
    expect(calledUrl).toBe(url);
    expect(Object.keys(body as object).sort()).toEqual(["razorpay_order_id", "razorpay_payment_id", "razorpay_signature"]);
    expect(body).toEqual(TRIPLE);
  });

  it("sends an admin's review sign-off as a note and nothing else", async () => {
    await paymentsApi.adminResolveReview("p1", "Checked with Razorpay.");
    expect(client.post).toHaveBeenCalledWith("/api/payments/admin/payments/p1/resolve-review/", {
      note: "Checked with Razorpay.",
    });
  });

  it("carries no amount, status or flag in the address of any read either", async () => {
    await paymentsApi.getAdvanceStatus("b1");
    await paymentsApi.getFinalStatus("b1");
    await paymentsApi.getSummary("b1");
    await paymentsApi.getHistory(2);
    await paymentsApi.getPaymentDetail("p1");
    await paymentsApi.adminGetPayment("p1");
    await paymentsApi.adminReconciliationOverview();
    const urls = client.get.mock.calls.map((call) => call[0] as string);
    expect(urls.length).toBe(7);
    for (const url of urls) expect(url).not.toMatch(/amount|currency|paid|captured|signature|secret/i);
  });
});
