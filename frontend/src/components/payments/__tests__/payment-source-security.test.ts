import { describe, expect, it } from "vitest";

import { allSources, paymentUiSources } from "@/test/source-files";

/**
 * These tests read the app's source, not its behaviour. They guard the
 * rules that are easiest to break by accident and hardest to see in a
 * diff: the browser holds no payment secret, does no money arithmetic,
 * and never decides that a payment is paid. Behaviour is tested beside
 * each component; this is the net underneath.
 */

const everything = allSources();
const paymentUi = paymentUiSources();

describe("payment UI source — the scan itself", () => {
  it("covers the files it is meant to, so a moved folder can't make every check pass on nothing", () => {
    const names = paymentUi.map((f) => f.file);
    expect(names.length).toBeGreaterThanOrEqual(15);
    for (const expected of [
      "components/payments/payment-phase-section.tsx",
      "components/payments/payment-summary-card.tsx",
      "components/payments/payment-history-list.tsx",
      "components/payments/customer-payment-detail.tsx",
      "components/payments/project-payment-panel.tsx",
      "components/payments/admin-payment-detail.tsx",
      "components/payments/reconciliation-overview-panel.tsx",
      "components/payments/payment-state-badge.tsx",
      "app/bookings/[id]/payment/page.tsx",
      "app/dashboard/payments/page.tsx",
      "app/dashboard/payments/[paymentId]/page.tsx",
      "app/admin/payments/page.tsx",
      "lib/payments-api.ts",
      "lib/razorpay-checkout.ts",
      "lib/use-payment-polling.ts",
      "types/payments.ts",
    ]) {
      expect(names).toContain(expected);
    }
    // Tests and fixtures are not the app.
    expect(names.filter((name) => name.includes("__tests__") || name.includes(".test."))).toEqual([]);
    expect(everything.map((f) => f.file).filter((name) => name.startsWith("test/"))).toEqual([]);
  });

  it("strips comments, so prose about a rule isn't mistaken for breaking it", async () => {
    const { withoutComments } = await import("@/test/source-files");
    const code = withoutComments(
      ["const url = 'https://example.com/x'; // calls toFixed", "/* parseFloat */ const a = 1;", "{/* console.log */}"].join("\n")
    );
    expect(code).toContain("https://example.com/x");
    expect(code).not.toMatch(/toFixed|parseFloat|console/);
  });
});

describe("payment UI source — no secret reaches the browser", () => {
  it("keeps the Razorpay key secret and webhook secret out of everything except the admin's write-only settings form", () => {
    const holders = everything
      .filter(({ code }) => /key_secret|webhook_secret/i.test(code))
      .map(({ file }) => file)
      .sort();
    expect(holders).toEqual(["app/admin/payment-settings/page.tsx", "types/configuration.ts"]);
  });

  it("shows those two fields only as password inputs that start empty — the server says whether they're set, never what they are", () => {
    const page = everything.find(({ file }) => file === "app/admin/payment-settings/page.tsx")!.code;
    expect(page.match(/type="password"/g)?.length ?? 0).toBeGreaterThanOrEqual(2);
    expect(page).toMatch(/razorpay_key_secret:\s*""/);
    expect(page).toMatch(/razorpay_webhook_secret:\s*""/);
    expect(page).not.toMatch(/data\??\.razorpay_(key|webhook)_secret\b(?!_is_set)/);
  });

  it("reads no secret-looking value from the build environment", () => {
    const names = new Set<string>();
    for (const { code } of everything) {
      for (const match of code.matchAll(/NEXT_PUBLIC_[A-Z0-9_]+/g)) names.add(match[0]);
    }
    expect([...names].sort()).toEqual(["NEXT_PUBLIC_API_URL", "NEXT_PUBLIC_SITE_URL"]);
    for (const name of names) expect(name).not.toMatch(/SECRET|KEY|TOKEN|PASSWORD|WEBHOOK|SIGNATURE/);
  });

  it("reads no server-side environment variable at all", () => {
    for (const { file, code } of everything) {
      for (const match of code.matchAll(/process\.env\.([A-Z0-9_]+)/g)) {
        expect(match[1], `${file} reads process.env.${match[1]}`).toMatch(/^(NEXT_PUBLIC_[A-Z0-9_]+|NODE_ENV)$/);
      }
    }
  });

  it("holds no Razorpay key id of its own — the checkout key comes from the backend with each order", () => {
    for (const { file, code } of everything) {
      expect(code, file).not.toMatch(/rzp_(test|live)_[A-Za-z0-9]{6,}/);
    }
  });

  it("touches the Razorpay signature only as a field of the data it forwards for the backend to check", () => {
    const holders = everything.filter(({ code }) => /razorpay_signature/.test(code)).map(({ file }) => file);
    expect(holders).toEqual(["types/payments.ts"]);
  });
});

describe("payment UI source — no money arithmetic, no status guesswork", () => {
  it("rounds, parses and formats no number — every figure is the backend's, shown as sent", () => {
    for (const { file, code } of paymentUi) {
      expect(code, `${file} rounds or parses a number`).not.toMatch(
        /parseFloat|parseInt|toFixed|toPrecision|Math\.(round|floor|ceil|trunc)/
      );
    }
  });

  it("turns a string into a number in one place only: asking whether a figure is above zero", () => {
    const uses = paymentUi.flatMap(({ file, code }) => [...code.matchAll(/\bNumber\(/g)].map(() => file));
    expect(uses).toEqual(["components/payments/payment-summary-card.tsx"]);
  });

  it("never combines a money field with an operator, and never converts rupees and paise", () => {
    const money = "(?:total_amount|advance_amount|final_amount|amount_paid|amount_due|overpaid_amount|amount_refunded|amount)";
    const combined = new RegExp(`\\b${money}\\b\\s*[-+*/%]\\s*[\\w(]|[\\w)]\\s*[-+*/%]\\s*\\b${money}\\b`);
    for (const { file, code } of paymentUi) {
      expect(code, `${file} does arithmetic on a money field`).not.toMatch(combined);
      expect(code, `${file} converts between rupees and paise`).not.toMatch(/[*/]\s*100\b/);
    }
  });

  it("never works out that a payment is paid from a raw status", () => {
    for (const { file, code } of paymentUi) {
      if (file === "types/payments.ts") continue;
      expect(code, `${file} names a settled status`).not.toMatch(/["'](?:CAPTURED|PARTIALLY_REFUNDED)["']/);
      expect(code, `${file} compares a payment's raw status with a literal`).not.toMatch(
        /\b(?:payment|order|attempt|transaction|advance|final)\w*\??\.status\s*[!=]==?\s*["']/
      );
    }
  });
});

describe("payment UI source — nothing leaks, nothing is injected", () => {
  it("writes nothing to the console, so nothing a payment carries can end up in a log", () => {
    for (const { file, code } of paymentUi) expect(code, file).not.toMatch(/\bconsole\./);
  });

  it("keeps no payment state in browser storage or cookies", () => {
    for (const { file, code } of paymentUi) {
      expect(code, file).not.toMatch(/localStorage|sessionStorage|indexedDB|document\.cookie/);
    }
  });

  it("injects no HTML and evaluates no string", () => {
    for (const { file, code } of paymentUi) {
      expect(code, file).not.toMatch(
        /dangerouslySetInnerHTML|\.innerHTML|outerHTML|insertAdjacentHTML|\beval\(|new Function\(|document\.write/
      );
    }
  });

  it("loads one outside script — Razorpay's own Checkout — and names no other host", () => {
    const urls = paymentUi.flatMap(({ file, code }) =>
      [...code.matchAll(/https?:\/\/[^\s"'`)]+/g)].map((match) => `${file} → ${match[0]}`)
    );
    expect(urls).toEqual(["lib/razorpay-checkout.ts → https://checkout.razorpay.com/v1/checkout.js"]);
    const scriptMakers = paymentUi
      .filter(({ code }) => /createElement\(\s*["']script["']\s*\)/.test(code))
      .map(({ file }) => file);
    expect(scriptMakers).toEqual(["lib/razorpay-checkout.ts"]);
  });
});
