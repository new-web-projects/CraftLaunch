import { describe, expect, it } from "vitest";

import { formatMoney } from "@/lib/utils";

// An explicit locale keeps these assertions independent of the machine
// running them; the app itself passes none and follows the browser.
describe("formatMoney", () => {
  it("formats rupees with the rupee sign and two decimals", () => {
    expect(formatMoney("1000.00", "INR", "en-US")).toBe("₹1,000.00");
    expect(formatMoney("499.5", "INR", "en-US")).toBe("₹499.50");
  });

  it("uses the symbol of whichever currency the backend sent — never a hardcoded one", () => {
    expect(formatMoney("1000.00", "USD", "en-US")).toBe("$1,000.00");
    expect(formatMoney("1000.00", "EUR", "en-US")).toBe("€1,000.00");
    expect(formatMoney("1000.00", "GBP", "en-US")).toBe("£1,000.00");
    expect(formatMoney("1000.00", "INR", "en-US")).not.toContain("$");
  });

  it("accepts a number as well as a decimal string", () => {
    expect(formatMoney(2500, "INR", "en-US")).toBe("₹2,500.00");
  });

  it("falls back to the raw code and amount for an unknown currency instead of throwing", () => {
    expect(formatMoney("12.5", "ZZZZ", "en-US")).toBe("ZZZZ 12.50");
  });

  it("falls back to what it was given when the amount isn't a number", () => {
    expect(formatMoney("not-a-number", "INR", "en-US")).toBe("INR not-a-number");
  });
});