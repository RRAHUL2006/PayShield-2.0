import { describe, expect, it } from "vitest";
import { formatMs, formatPaise, newIdempotencyKey, pct, rupeesToPaise, toneFor } from "../lib/format";

describe("formatPaise", () => {
  it("formats rupees with Indian grouping and two decimals", () => {
    expect(formatPaise(123456789)).toBe("₹12,34,567.89");
    expect(formatPaise(5)).toBe("₹0.05");
    expect(formatPaise(100)).toBe("₹1.00");
  });
  it("handles negatives, missing values and other currencies", () => {
    expect(formatPaise(-250)).toBe("-₹2.50");
    expect(formatPaise(null)).toBe("—");
    expect(formatPaise(undefined)).toBe("—");
    expect(formatPaise(1999, "USD")).toBe("$19.99");
  });
});

describe("rupeesToPaise", () => {
  it("converts exactly with no floating point error", () => {
    expect(rupeesToPaise("499.50")).toBe(49950);
    expect(rupeesToPaise("0.1")).toBe(10);
    expect(rupeesToPaise("1")).toBe(100);
    expect(rupeesToPaise("19.99")).toBe(1999);
  });
  it("rejects anything that is not a plain amount", () => {
    for (const bad of ["", "abc", "-5", "1.234", "1,000", "1e3", " "]) expect(rupeesToPaise(bad)).toBeNull();
  });
});

describe("misc formatting", () => {
  it("formats latency and percentages", () => {
    expect(formatMs(12.34)).toBe("12.3 ms");
    expect(formatMs(2500)).toBe("2.50 s");
    expect(formatMs(null)).toBe("—");
    expect(pct(99.123)).toBe("99.12%");
    expect(pct(null)).toBe("—");
  });
  it("maps statuses to tones", () => {
    expect(toneFor("SUCCEEDED")).toBe("good");
    expect(toneFor("FAILED")).toBe("bad");
    expect(toneFor("REQUIRES_RECONCILIATION")).toBe("warn");
    expect(toneFor("SOMETHING_NEW")).toBe("neutral");
    expect(toneFor(null)).toBe("neutral");
  });
  it("generates distinct idempotency keys", () => {
    expect(newIdempotencyKey()).not.toBe(newIdempotencyKey());
  });
});
