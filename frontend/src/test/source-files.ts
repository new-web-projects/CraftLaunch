import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

/**
 * Reads the app's own source for the tests that check what the code
 * *contains* — no secret, no money arithmetic, no fixed widths — rather
 * than what it does when it runs. Test files and fixtures are not part
 * of the app and are never scanned.
 */

export const SRC_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

export interface SourceFile {
  /** Path relative to `src/`, with forward slashes. */
  file: string;
  /** The code, with its comments removed (see `withoutComments`). */
  code: string;
}

function walk(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) {
      const skip = name === "__tests__" || name === "node_modules" || full === path.join(SRC_ROOT, "test");
      return skip ? [] : walk(full);
    }
    return /\.(ts|tsx)$/.test(name) && !/\.test\.(ts|tsx)$/.test(name) ? [full] : [];
  });
}

/**
 * The code without its comments, so a doc comment that *names* a thing
 * ("never calls toFixed") isn't mistaken for code that uses it. Block
 * comments go whole; a `//` comment goes unless the `//` follows a colon
 * or a quote (a URL, a string).
 */
export function withoutComments(source: string): string {
  return source.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:"'`\w])\/\/.*$/gm, "$1");
}

function load(files: string[]): SourceFile[] {
  return files.map((full) => ({
    file: path.relative(SRC_ROOT, full).split(path.sep).join("/"),
    code: withoutComments(readFileSync(full, "utf8")),
  }));
}

/** Every file of the app. */
export function allSources(): SourceFile[] {
  return load(walk(SRC_ROOT));
}

const PAYMENT_UI_DIRECTORIES = [
  "components/payments",
  "app/bookings/[id]/payment",
  "app/dashboard/payments",
  "app/admin/payments",
];

const PAYMENT_UI_FILES = ["lib/payments-api.ts", "lib/use-payment-polling.ts", "lib/razorpay-checkout.ts", "types/payments.ts"];

/** The screens, components and helpers that show or move a payment. */
export function paymentUiSources(): SourceFile[] {
  return load([
    ...PAYMENT_UI_DIRECTORIES.flatMap((dir) => walk(path.join(SRC_ROOT, dir))),
    ...PAYMENT_UI_FILES.map((file) => path.join(SRC_ROOT, file)),
  ]);
}
