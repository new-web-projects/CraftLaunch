import { beforeEach, describe, expect, it, vi } from "vitest";

const client = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("@/lib/api-client", () => ({ apiClient: client }));

import { paymentsApi } from "../payments-api";

beforeEach(() => {
  vi.resetAllMocks();
  client.get.mockResolvedValue({});
  client.post.mockResolvedValue({});
});

describe("paymentsApi.adminListPayments", () => {
  const LIST = "/api/payments/admin/payments/";

  it("asks for everything when there are no filters", async () => {
    await paymentsApi.adminListPayments();
    expect(client.get).toHaveBeenCalledWith(LIST);
  });

  it("sends a status filter", async () => {
    await paymentsApi.adminListPayments({ status: "CAPTURED" });
    expect(client.get).toHaveBeenCalledWith(`${LIST}?status=CAPTURED`);
  });

  it("sends the review filter as the flag the backend reads", async () => {
    await paymentsApi.adminListPayments({ needsReview: true });
    expect(client.get).toHaveBeenCalledWith(`${LIST}?needs_review=true`);
  });

  it("combines filters", async () => {
    await paymentsApi.adminListPayments({ status: "FAILED", phase: "ADVANCE_PAYMENT", needsReview: true });
    const url = client.get.mock.calls[0][0] as string;
    const params = new URL(url, "http://localhost").searchParams;
    expect(params.get("status")).toBe("FAILED");
    expect(params.get("phase")).toBe("ADVANCE_PAYMENT");
    expect(params.get("needs_review")).toBe("true");
  });

  it("asks for a later page", async () => {
    await paymentsApi.adminListPayments({ page: 2 });
    expect(client.get).toHaveBeenCalledWith(`${LIST}?page=2`);
  });

  it("leaves the first page out of the query", async () => {
    await paymentsApi.adminListPayments({ page: 1 });
    expect(client.get).toHaveBeenCalledWith(LIST);
  });

  it("keeps the filters when it asks for a page", async () => {
    await paymentsApi.adminListPayments({ needsReview: true, page: 3 });
    const params = new URL(client.get.mock.calls[0][0] as string, "http://localhost").searchParams;
    expect(params.get("needs_review")).toBe("true");
    expect(params.get("page")).toBe("3");
  });

  it("leaves a filter that is switched off out of the query", async () => {
    await paymentsApi.adminListPayments({ needsReview: false, status: "" });
    expect(client.get).toHaveBeenCalledWith(LIST);
  });
});

describe("paymentsApi — admin actions", () => {
  it("reads one payment's detail", async () => {
    await paymentsApi.adminGetPayment("abc");
    expect(client.get).toHaveBeenCalledWith("/api/payments/admin/payments/abc/");
  });

  it("asks the backend to check a payment against Razorpay", async () => {
    await paymentsApi.adminReconcilePayment("abc");
    expect(client.post).toHaveBeenCalledWith("/api/payments/admin/payments/abc/reconcile/", {});
  });

  it("sends the review note with a sign-off", async () => {
    await paymentsApi.adminResolveReview("abc", "Checked.");
    expect(client.post).toHaveBeenCalledWith("/api/payments/admin/payments/abc/resolve-review/", { note: "Checked." });
  });
});