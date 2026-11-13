import "@testing-library/jest-dom/vitest";

import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

// Testing Library only auto-unmounts between tests when the test
// runner exposes globals; this project imports describe/it/expect
// explicitly instead, so unmount here.
afterEach(() => {
  cleanup();
});