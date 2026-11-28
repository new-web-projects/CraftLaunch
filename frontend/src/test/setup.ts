import "@testing-library/jest-dom/vitest";

import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

// React reports invalid HTML nesting — a <div> inside a <p>, a <button>
// inside a <button> — as a console error, and in a browser as a hydration
// error. Left as console noise it is easy to miss (a badge, which is a
// <div>, once ended up inside a <p> that way), so a test that renders one
// now fails, naming it.
//
// This wraps console.error directly rather than spying on it, so a test
// file's own vi.resetAllMocks() can't switch the check off.
const NESTING_ERROR = /cannot (?:contain|be a descendant of)|validateDOMNesting/;
let nestingErrors: string[] = [];

const reportToConsole = console.error;
console.error = (...args: unknown[]) => {
  const text = args.map(String).join(" ");
  if (NESTING_ERROR.test(text)) nestingErrors.push(text.split("\n")[0]);
  reportToConsole(...args);
};

// Testing Library only auto-unmounts between tests when the test
// runner exposes globals; this project imports describe/it/expect
// explicitly instead, so unmount here.
afterEach(() => {
  cleanup();
  const found = [...new Set(nestingErrors)];
  nestingErrors = [];
  if (found.length > 0) {
    throw new Error(`A component rendered invalid HTML nesting: ${found.join(" | ")}`);
  }
});
