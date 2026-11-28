import { describe, expect, it } from "vitest";

import { CUSTOMER_NAV, DEVELOPER_NAV } from "../dashboard-nav-config";

describe("dashboard navigation and payments", () => {
  it("gives the customer a Payments link to their payments page", () => {
    const payments = CUSTOMER_NAV.filter((item) => item.href === "/dashboard/payments");

    expect(payments).toHaveLength(1);
    expect(payments[0].label).toBe("Payments");
  });

  it("gives the developer no payments link — their view of payments is a status on the project, with no amounts", () => {
    expect(DEVELOPER_NAV.some((item) => item.href.startsWith("/dashboard/payments"))).toBe(false);
    expect(DEVELOPER_NAV.some((item) => /payment/i.test(item.label))).toBe(false);
  });

  it("does not link to the admin payments screen from either dashboard", () => {
    for (const item of [...CUSTOMER_NAV, ...DEVELOPER_NAV]) {
      expect(item.href.startsWith("/admin"), item.label).toBe(false);
    }
  });
});
