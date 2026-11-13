import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/types/auth";

import { apiClient, getAccessToken, setAccessToken } from "../api-client";

// Only `fetch` is faked. Everything above it — the Bearer header, the
// refresh-and-retry on a 401, the upload and download helpers — is the
// real code, so these tests pin what actually goes over the wire.

const fetchMock = vi.fn<typeof fetch>();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  setAccessToken("old-token");
});

afterEach(() => {
  vi.unstubAllGlobals();
  setAccessToken(null);
});

// --- helpers --------------------------------------------------------------

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

/** What the API sends for a streamed local file. */
function fileResponse(bytes: string, contentType = "application/pdf", headers: Record<string, string> = {}): Response {
  return new Response(bytes, {
    status: 200,
    headers: {
      "Content-Type": contentType,
      "Content-Disposition": 'attachment; filename="report.pdf"',
      ...headers,
    },
  });
}

const UNAUTHORIZED = () => jsonResponse({ detail: "Given token not valid for any token type" }, 401);
const REFRESHED = (access = "new-token") => jsonResponse({ access });

function callUrl(index: number): string {
  return String(fetchMock.mock.calls[index][0]);
}
function callInit(index: number): RequestInit {
  return (fetchMock.mock.calls[index][1] ?? {}) as RequestInit;
}
function callHeaders(index: number): Record<string, string> {
  return (callInit(index).headers ?? {}) as Record<string, string>;
}

// --- JSON requests --------------------------------------------------------

describe("apiClient — JSON requests", () => {
  it("sends the access token as a Bearer header, with the cookies", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ ok: true }));

    await expect(apiClient.get("/api/things/")).resolves.toEqual({ ok: true });

    expect(callUrl(0)).toMatch(/\/api\/things\/$/);
    expect(callInit(0).credentials).toBe("include");
    expect(callHeaders(0).Authorization).toBe("Bearer old-token");
  });

  it("sends no Authorization header when signed out", async () => {
    setAccessToken(null);
    fetchMock.mockResolvedValueOnce(jsonResponse({}));

    await apiClient.get("/api/things/");

    expect(callHeaders(0)).not.toHaveProperty("Authorization");
  });

  it("stringifies a body and says it is JSON", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: 1 }, 201));

    await apiClient.post("/api/things/", { name: "x" });

    expect(callInit(0).method).toBe("POST");
    expect(callInit(0).body).toBe('{"name":"x"}');
    expect(callHeaders(0)["Content-Type"]).toBe("application/json");
  });

  it("passes caller headers through (the booking idempotency key)", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({}, 201));

    await apiClient.post("/api/bookings/", {}, { headers: { "Idempotency-Key": "k-1" } });

    expect(callHeaders(0)["Idempotency-Key"]).toBe("k-1");
    expect(callHeaders(0).Authorization).toBe("Bearer old-token");
  });

  it("resolves a 204 to undefined", async () => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));

    await expect(apiClient.delete("/api/things/1/")).resolves.toBeUndefined();
  });

  it("turns an error response into an ApiError carrying the API's reason", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: ["This project is closed."] }, 400));

    const error = await apiClient.post("/api/things/", {}).catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 400, message: "This project is closed." });
  });

  it("reads a field-keyed error too", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ website_name: ["Enter a valid name."] }, 400));

    await expect(apiClient.post("/api/things/", {})).rejects.toMatchObject({
      status: 400,
      message: "Enter a valid name.",
    });
  });
});

// --- expired access token -------------------------------------------------

describe("apiClient — an expired access token", () => {
  it("is refreshed once and the request retried with the new token", async () => {
    fetchMock
      .mockResolvedValueOnce(UNAUTHORIZED())
      .mockResolvedValueOnce(REFRESHED("new-token"))
      .mockResolvedValueOnce(jsonResponse({ ok: true }));

    await expect(apiClient.get("/api/things/")).resolves.toEqual({ ok: true });

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(callUrl(1)).toMatch(/\/api\/auth\/refresh\/$/);
    expect(callInit(1)).toMatchObject({ method: "POST", credentials: "include" });
    expect(callHeaders(2).Authorization).toBe("Bearer new-token");
    expect(getAccessToken()).toBe("new-token");
  });

  it("reports the original 401 when the refresh is refused", async () => {
    fetchMock
      .mockResolvedValueOnce(UNAUTHORIZED())
      .mockResolvedValueOnce(jsonResponse({ detail: "Refresh token revoked" }, 401));

    await expect(apiClient.get("/api/things/")).rejects.toMatchObject({ status: 401 });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(getAccessToken()).toBe("old-token");
  });

  it("reports the original 401 when the refresh cannot reach the server", async () => {
    fetchMock.mockResolvedValueOnce(UNAUTHORIZED()).mockRejectedValueOnce(new TypeError("Failed to fetch"));

    await expect(apiClient.get("/api/things/")).rejects.toMatchObject({ status: 401 });
  });

  it("retries only once — a second 401 is reported, not refreshed again", async () => {
    fetchMock
      .mockResolvedValueOnce(UNAUTHORIZED())
      .mockResolvedValueOnce(REFRESHED())
      .mockResolvedValueOnce(UNAUTHORIZED());

    await expect(apiClient.get("/api/things/")).rejects.toMatchObject({ status: 401 });

    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("is not refreshed at all for a call that opts out (login)", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: "No active account found" }, 401));

    await expect(apiClient.post("/api/auth/login/", {}, { skipAuthRetry: true })).rejects.toMatchObject({
      status: 401,
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("shares one refresh between requests that fail together", async () => {
    let releaseRefresh: (response: Response) => void = () => {};
    const refreshGate = new Promise<Response>((resolve) => {
      releaseRefresh = resolve;
    });
    let refreshCalls = 0;
    fetchMock.mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/api/auth/refresh/")) {
        refreshCalls += 1;
        return refreshGate;
      }
      const auth = ((init?.headers ?? {}) as Record<string, string>).Authorization;
      return auth === "Bearer new-token" ? jsonResponse({ url }) : UNAUTHORIZED();
    });

    const first = apiClient.get<{ url: string }>("/api/a/");
    const second = apiClient.get<{ url: string }>("/api/b/");
    await vi.waitFor(() => expect(refreshCalls).toBe(1));
    releaseRefresh(REFRESHED("new-token"));

    const [a, b] = await Promise.all([first, second]);
    expect(a.url).toMatch(/\/api\/a\/$/);
    expect(b.url).toMatch(/\/api\/b\/$/);
    expect(refreshCalls).toBe(1);
  });
});

// --- uploads --------------------------------------------------------------

describe("apiClient.upload", () => {
  function formWithFile(): FormData {
    const form = new FormData();
    form.append("file", new File(["hello"], "brief.txt", { type: "text/plain" }));
    return form;
  }

  it("sends the form as it is, leaving the Content-Type to the browser", async () => {
    const form = formWithFile();
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: "a1" }, 201));

    await expect(apiClient.upload("/api/bookings/b1/attachments/", form)).resolves.toEqual({ id: "a1" });

    expect(callInit(0).method).toBe("POST");
    expect(callInit(0).body).toBe(form);
    expect(Object.keys(callHeaders(0)).map((h) => h.toLowerCase())).not.toContain("content-type");
    expect(callHeaders(0).Authorization).toBe("Bearer old-token");
    expect(callInit(0).credentials).toBe("include");
  });

  it("survives an expired access token: refreshed, then the same upload retried", async () => {
    const form = formWithFile();
    fetchMock
      .mockResolvedValueOnce(UNAUTHORIZED())
      .mockResolvedValueOnce(REFRESHED("new-token"))
      .mockResolvedValueOnce(jsonResponse({ id: "a1" }, 201));

    await expect(apiClient.upload("/api/bookings/b1/attachments/", form)).resolves.toEqual({ id: "a1" });

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(callHeaders(2).Authorization).toBe("Bearer new-token");
    expect(callInit(2).body).toBe(form);
  });

  it("gives up with the 401 when the session cannot be refreshed", async () => {
    fetchMock
      .mockResolvedValueOnce(UNAUTHORIZED())
      .mockResolvedValueOnce(jsonResponse({ detail: "Refresh token revoked" }, 401));

    await expect(apiClient.upload("/api/up/", formWithFile())).rejects.toMatchObject({ status: 401 });
  });

  it("reports the API's reason when it refuses the file", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: "That file type is not allowed." }, 400));

    const error = await apiClient.upload("/api/up/", formWithFile()).catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 400, message: "That file type is not allowed." });
  });

  it("reports a refusal that has no JSON body by its status text", async () => {
    fetchMock.mockResolvedValueOnce(new Response("<html>too big</html>", { status: 413, statusText: "Payload Too Large" }));

    await expect(apiClient.upload("/api/up/", formWithFile())).rejects.toMatchObject({ status: 413 });
  });
});

// --- downloads ------------------------------------------------------------

describe("apiClient.download", () => {
  it("returns a streamed file as a blob, authenticated", async () => {
    fetchMock.mockResolvedValueOnce(fileResponse("the file bytes"));

    const result = await apiClient.download("/api/bookings/b1/attachments/a1/download/");

    expect(result.kind).toBe("file");
    if (result.kind !== "file") throw new Error("unreachable");
    await expect(result.blob.text()).resolves.toBe("the file bytes");
    expect(callInit(0).method).toBe("GET");
    expect(callHeaders(0).Authorization).toBe("Bearer old-token");
  });

  it("returns a cloud-storage link as a url", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ url: "https://bucket.example/signed?sig=abc" }));

    await expect(apiClient.download("/api/x/")).resolves.toEqual({
      kind: "url",
      url: "https://bucket.example/signed?sig=abc",
    });
  });

  it("does not mistake a file that is itself JSON for a link", async () => {
    const body = JSON.stringify({ url: "https://example.com/not-a-redirect" });
    fetchMock.mockResolvedValueOnce(
      fileResponse(body, "application/json", { "Content-Disposition": 'attachment; filename="data.json"' }),
    );

    const result = await apiClient.download("/api/x/");

    expect(result.kind).toBe("file");
    if (result.kind !== "file") throw new Error("unreachable");
    await expect(result.blob.text()).resolves.toBe(body);
  });

  it("still hands back the bytes when a JSON response turns out to have no link in it", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ something: "else" }));

    const result = await apiClient.download("/api/x/");

    expect(result.kind).toBe("file");
    if (result.kind !== "file") throw new Error("unreachable");
    await expect(result.blob.text()).resolves.toBe('{"something":"else"}');
  });

  it("reports the API's reason when the file is refused", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: "Not found." }, 404));

    const error = await apiClient.download("/api/x/").catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 404, message: "Not found." });
  });

  it("survives an expired access token", async () => {
    fetchMock
      .mockResolvedValueOnce(UNAUTHORIZED())
      .mockResolvedValueOnce(REFRESHED("new-token"))
      .mockResolvedValueOnce(fileResponse("bytes after refresh"));

    const result = await apiClient.download("/api/x/");

    expect(result.kind).toBe("file");
    expect(callHeaders(2).Authorization).toBe("Bearer new-token");
  });
});