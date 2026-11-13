import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/types/auth";
import type { CreateBookingInput } from "@/types/bookings";

import { setAccessToken } from "../api-client";
import { bookingsApi } from "../bookings-api";

// Only `fetch` is faked (plus the two browser features jsdom lacks: object
// URLs, and a link click that would navigate). Everything between the
// button and the network is the real code.

const fetchMock = vi.fn<typeof fetch>();

const BLOB_URL = "blob:http://localhost/3f0c-object-url";

interface Click {
  href: string;
  download: string;
  rel: string;
  attachedToDocument: boolean;
}
let clicks: Click[];
let createObjectURL: ReturnType<typeof vi.fn>;
let revokeObjectURL: ReturnType<typeof vi.fn>;
const originalUrlStatics = {
  createObjectURL: Object.getOwnPropertyDescriptor(URL, "createObjectURL"),
  revokeObjectURL: Object.getOwnPropertyDescriptor(URL, "revokeObjectURL"),
};

function setUrlStatic(name: "createObjectURL" | "revokeObjectURL", value: unknown) {
  Object.defineProperty(URL, name, { value, configurable: true, writable: true });
}
function restoreUrlStatic(name: "createObjectURL" | "revokeObjectURL") {
  const original = originalUrlStatics[name];
  if (original) Object.defineProperty(URL, name, original);
  else delete (URL as unknown as Record<string, unknown>)[name];
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  setAccessToken("old-token");

  createObjectURL = vi.fn(() => BLOB_URL);
  revokeObjectURL = vi.fn();
  setUrlStatic("createObjectURL", createObjectURL);
  setUrlStatic("revokeObjectURL", revokeObjectURL);

  clicks = [];
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    clicks.push({
      href: this.href,
      download: this.download,
      rel: this.rel,
      attachedToDocument: this.isConnected,
    });
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  restoreUrlStatic("createObjectURL");
  restoreUrlStatic("revokeObjectURL");
  setAccessToken(null);
});

// --- helpers --------------------------------------------------------------

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}
function streamedFile(bytes = "file bytes"): Response {
  return new Response(bytes, {
    status: 200,
    headers: { "Content-Type": "application/pdf", "Content-Disposition": 'attachment; filename="x.pdf"' },
  });
}
function callUrl(index: number): string {
  return String(fetchMock.mock.calls[index][0]);
}
function callInit(index: number): RequestInit {
  return (fetchMock.mock.calls[index][1] ?? {}) as RequestInit;
}
function callHeaders(index: number): Record<string, string> {
  return (callInit(index).headers ?? {}) as Record<string, string>;
}

// --- downloads ------------------------------------------------------------

describe("bookingsApi.downloadAttachment", () => {
  it("fetches the file through the authenticated endpoint and saves it under its own name", async () => {
    fetchMock.mockResolvedValueOnce(streamedFile());

    await bookingsApi.downloadAttachment("b1", "a1", "spec sheet.pdf");

    expect(callUrl(0)).toMatch(/\/api\/bookings\/b1\/attachments\/a1\/download\/$/);
    expect(callHeaders(0).Authorization).toBe("Bearer old-token");
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    // The bytes the API sent are what gets saved. (Checked by size and type:
    // jsdom's own Blob class is not the one fetch() returns.)
    const saved = createObjectURL.mock.calls[0][0] as Blob;
    expect(saved.size).toBe("file bytes".length);
    expect(saved.type).toBe("application/pdf");
    expect(clicks).toEqual([
      { href: BLOB_URL, download: "spec sheet.pdf", rel: "noopener", attachedToDocument: true },
    ]);
  });

  it("leaves no link behind in the page", async () => {
    fetchMock.mockResolvedValueOnce(streamedFile());

    await bookingsApi.downloadAttachment("b1", "a1", "spec.pdf");

    expect(document.querySelector("a[download]")).toBeNull();
  });

  it("releases the object URL a while later, not while the browser may still be reading it", async () => {
    fetchMock.mockResolvedValueOnce(streamedFile());
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });

    await bookingsApi.downloadAttachment("b1", "a1", "spec.pdf");

    expect(revokeObjectURL).not.toHaveBeenCalled();
    vi.advanceTimersByTime(9_999);
    expect(revokeObjectURL).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(revokeObjectURL).toHaveBeenCalledWith(BLOB_URL);
  });

  it("points the browser straight at a cloud-storage link, with nothing to release", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ url: "https://bucket.example/signed?sig=abc" }));
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });

    await bookingsApi.downloadAttachment("b1", "a1", "report.pdf");

    expect(createObjectURL).not.toHaveBeenCalled();
    expect(clicks).toEqual([
      { href: "https://bucket.example/signed?sig=abc", download: "report.pdf", rel: "noopener", attachedToDocument: true },
    ]);
    vi.advanceTimersByTime(60_000);
    expect(revokeObjectURL).not.toHaveBeenCalled();
  });

  it("saves nothing when the API refuses, and says why", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: "Not found." }, 404));

    const error = await bookingsApi.downloadAttachment("b1", "a1", "spec.pdf").catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 404, message: "Not found." });
    expect(clicks).toEqual([]);
    expect(createObjectURL).not.toHaveBeenCalled();
  });

  it("survives an expired access token", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ detail: "Given token not valid for any token type" }, 401))
      .mockResolvedValueOnce(jsonResponse({ access: "new-token" }))
      .mockResolvedValueOnce(streamedFile());

    await bookingsApi.downloadAttachment("b1", "a1", "spec.pdf");

    expect(callHeaders(2).Authorization).toBe("Bearer new-token");
    expect(clicks).toHaveLength(1);
  });
});

// --- uploads and deletes --------------------------------------------------

describe("bookingsApi.uploadAttachment", () => {
  const brief = () => new File(["hello"], "brief.txt", { type: "text/plain" });

  it("posts the file as multipart form data to the booking's attachments", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: "a1" }, 201));

    await expect(bookingsApi.uploadAttachment("b1", brief())).resolves.toEqual({ id: "a1" });

    expect(callUrl(0)).toMatch(/\/api\/bookings\/b1\/attachments\/$/);
    expect(callInit(0).method).toBe("POST");
    const body = callInit(0).body as FormData;
    expect((body.get("file") as File).name).toBe("brief.txt");
    expect(Object.keys(callHeaders(0)).map((h) => h.toLowerCase())).not.toContain("content-type");
  });

  it("survives an expired access token", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ detail: "Given token not valid for any token type" }, 401))
      .mockResolvedValueOnce(jsonResponse({ access: "new-token" }))
      .mockResolvedValueOnce(jsonResponse({ id: "a1" }, 201));

    await expect(bookingsApi.uploadAttachment("b1", brief())).resolves.toEqual({ id: "a1" });

    expect(callHeaders(2).Authorization).toBe("Bearer new-token");
  });

  it("reports why the API refused the file", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: ["This project is closed."] }, 400));

    await expect(bookingsApi.uploadAttachment("b1", brief())).rejects.toMatchObject({
      status: 400,
      message: "This project is closed.",
    });
  });
});

describe("bookingsApi.deleteAttachment", () => {
  it("deletes through the attachment's own endpoint", async () => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));

    await expect(bookingsApi.deleteAttachment("b1", "a1")).resolves.toBeUndefined();

    expect(callUrl(0)).toMatch(/\/api\/bookings\/b1\/attachments\/a1\/$/);
    expect(callInit(0).method).toBe("DELETE");
  });

  it("reports why the API refused", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: ["This file is part of a delivery and can't be removed."] }, 400));

    await expect(bookingsApi.deleteAttachment("b1", "a1")).rejects.toMatchObject({
      status: 400,
      message: "This file is part of a delivery and can't be removed.",
    });
  });
});

// --- notes ----------------------------------------------------------------

describe("bookingsApi.addNote", () => {
  it("posts a note that everyone on the project can see by default", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: 1 }, 201));

    await bookingsApi.addNote("b1", "Hello");

    expect(callUrl(0)).toMatch(/\/api\/bookings\/b1\/notes\/$/);
    expect(JSON.parse(String(callInit(0).body))).toEqual({ content: "Hello", is_internal: false });
  });

  it("posts an internal note when asked to", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: 2 }, 201));

    await bookingsApi.addNote("b1", "Staff only", true);

    expect(JSON.parse(String(callInit(0).body))).toEqual({ content: "Staff only", is_internal: true });
  });

  it("reports why the API refused (a non-admin marking a note internal)", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: "Only admins can mark a note as internal." }, 403));

    await expect(bookingsApi.addNote("b1", "x", true)).rejects.toMatchObject({
      status: 403,
      message: "Only admins can mark a note as internal.",
    });
  });
});

// --- creating a booking ---------------------------------------------------

describe("bookingsApi.create", () => {
  it("sends the idempotency key in the Idempotency-Key header the API reads", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: "b1" }, 201));

    await bookingsApi.create({ package: 1, website_name: "Café Deluxe" } as CreateBookingInput, "key-123");

    expect(callUrl(0)).toMatch(/\/api\/bookings\/$/);
    expect(callHeaders(0)["Idempotency-Key"]).toBe("key-123");
    expect(callHeaders(0)["Content-Type"]).toBe("application/json");
    expect(JSON.parse(String(callInit(0).body))).toMatchObject({ website_name: "Café Deluxe" });
  });
});