import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

import { BOOKING_NAME_PATTERN, bookingNameSchema } from "@/lib/booking-validation";

// The same accept/reject vectors backend/apps/bookings/tests/
// test_booking_validation.py runs against validators.is_valid_name.
// Read with fs rather than imported: this file is type-checked by
// `next build`, whose Docker build context contains frontend/ only —
// a TypeScript import reaching into ../shared would not resolve there.
const vectors: { valid: string[]; invalid: string[] } = JSON.parse(
  readFileSync(path.resolve(__dirname, "../../../../shared/contracts/name-validation.json"), "utf-8")
);

describe("booking name rule (shared vectors with the backend)", () => {
  it("has vectors to run", () => {
    expect(vectors.valid.length).toBeGreaterThan(5);
    expect(vectors.invalid.length).toBeGreaterThan(5);
  });

  it.each(vectors.valid.map((v) => [v]))("accepts %j", (value) => {
    expect(BOOKING_NAME_PATTERN.test(value)).toBe(true);
    expect(bookingNameSchema.safeParse(value).success).toBe(true);
  });

  it.each(vectors.invalid.map((v) => [v]))("rejects %j", (value) => {
    // The schema's own min-length check covers "" and "A"; the pattern
    // itself must also refuse every vector except those too short for
    // it to be reachable.
    expect(bookingNameSchema.safeParse(value).success).toBe(false);
    if (value.length >= 2) expect(BOOKING_NAME_PATTERN.test(value)).toBe(false);
  });

  it("trims surrounding whitespace before validating, as the backend does", () => {
    const parsed = bookingNameSchema.safeParse("  Acme Co  ");
    expect(parsed.success).toBe(true);
    if (parsed.success) expect(parsed.data).toBe("Acme Co");
  });

  it("accepts the exact case that used to pass the server and fail the form", () => {
    expect(bookingNameSchema.safeParse("Café Müller").success).toBe(true);
  });
});