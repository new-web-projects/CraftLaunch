import { describe, expect, it } from "vitest";

import { paymentUiSources } from "@/test/source-files";

/**
 * Layout rules, read from the source. jsdom lays nothing out, so these
 * can't prove that a screen fits a phone — rendering the screens in a real
 * browser at 320–1280 px did that. But every rule here is a mistake that
 * check found in this code (a page that grew to its widest word, amounts
 * printed over each other in a two-column grid, a reference ID pushed out
 * of its card), written down so it can't come back unnoticed.
 */

interface ClassList {
  file: string;
  tokens: string[];
  text: string;
}

/** Every class list written as className="…", className={`…`} or
 * className={cn("…", …)}. */
function classLists(file: string, code: string): ClassList[] {
  const lists: ClassList[] = [];
  for (const match of code.matchAll(/className=(?:"([^"]*)"|\{`([^`]*)`\}|\{cn\(([^)]*)\)\})/g)) {
    const text =
      match[1] ?? match[2] ?? [...(match[3] ?? "").matchAll(/"([^"]*)"/g)].map((quoted) => quoted[1]).join(" ");
    lists.push({ file, tokens: text.split(/\s+/).filter(Boolean), text });
  }
  return lists;
}

const paymentUi = paymentUiSources();
const lists = paymentUi.flatMap(({ file, code }) => classLists(file, code));

describe("payment UI layout — rules a real browser taught", () => {
  it("reads the class lists it is meant to check, so the rules below can't pass on nothing", () => {
    expect(lists.length).toBeGreaterThanOrEqual(150);
    expect(lists.some(({ tokens }) => tokens.includes("grid"))).toBe(true);
  });

  it("fixes no width a phone can't hold", () => {
    for (const { file, tokens } of lists) {
      for (const token of tokens) {
        expect(token, `${file}: a fixed width`).not.toMatch(/^(?:min-)?w-\[\d+(?:px|rem|vw)\]$/);
        expect(token, `${file}: a width over 18rem`).not.toMatch(/^w-(?:7[2-9]|[89]\d|\d{3,})$/);
      }
    }
    for (const { file, code } of paymentUi) expect(code, `${file}: an inline width`).not.toMatch(/style=\{\{[^}]*width/);
  });

  it("never lays out three or more columns without a breakpoint", () => {
    for (const { file, tokens } of lists) {
      for (const token of tokens) expect(token, file).not.toMatch(/^grid-cols-(?:[3-9]|1[0-2])$/);
    }
  });

  it("gives every grid that changes its columns at a breakpoint a base column count — a bare grid grows to its widest word instead of shrinking", () => {
    let responsive = 0;
    for (const { file, tokens, text } of lists) {
      if (!tokens.some((token) => /^(?:sm|md|lg|xl|min-\[\d+px\]):grid-cols-/.test(token))) continue;
      responsive += 1;
      expect(
        tokens.some((token) => /^grid-cols-\d+$/.test(token)),
        `${file}: "${text}"`
      ).toBe(true);
    }
    expect(responsive).toBeGreaterThanOrEqual(5);
  });

  it("uses two columns on a phone only where the cells hold a few short words or digits, never a money figure", () => {
    const twoUp = lists.filter(({ tokens }) => tokens.includes("grid-cols-2")).map(({ file }) => file);
    expect(twoUp.sort()).toEqual([
      "components/payments/project-payment-panel.tsx", // the developer's "Paid / Not paid yet"
      "components/payments/reconciliation-overview-panel.tsx", // four small counts
    ]);
  });

  it("gives every centred page column the full width up to its maximum, so one long word can't make it wider than the screen", () => {
    let columns = 0;
    for (const { file, tokens, text } of lists) {
      if (!tokens.includes("mx-auto") || !tokens.some((token) => token.startsWith("max-w-"))) continue;
      columns += 1;
      expect(tokens, `${file}: "${text}"`).toContain("w-full");
    }
    expect(columns).toBeGreaterThanOrEqual(3);
  });

  it("lets every identifier in a fixed-width font break or truncate", () => {
    let identifiers = 0;
    for (const { file, tokens, text } of lists) {
      if (!tokens.includes("font-mono")) continue;
      identifiers += 1;
      expect(
        tokens.some((token) => token === "break-all" || token === "truncate"),
        `${file}: "${text}"`
      ).toBe(true);
    }
    expect(identifiers).toBeGreaterThanOrEqual(7);
  });
});
