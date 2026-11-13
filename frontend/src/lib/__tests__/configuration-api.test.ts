import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/types/auth";

import { getAccessToken, setAccessToken } from "../api-client";
import { configurationApi } from "../configuration-api";

// Only `fetch` is faked, so this is the request the Brand Settings page
// really makes when an admin picks a logo.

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

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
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

const LOGO = () => new File(["\u0089PNG"], "logo.png", { type: "image/png" });

describe("configurationApi.uploadAsset", () => {
  it("posts the file to that asset's endpoint, authenticated", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ url: "http://api.example/media/site-config/logo.png", asset: "logo" }));

    const saved = await configurationApi.uploadAsset("logo", LOGO());

    expect(saved).toEqual({ url: "http://api.example/media/site-config/logo.png", asset: "logo" });
    expect(callUrl(0)).toMatch(/\/api\/settings\/site\/assets\/logo\/$/);
    expect(callInit(0).method).toBe("POST");
    expect(callInit(0).credentials).toBe("include");
    expect(callHeaders(0).Authorization).toBe("Bearer old-token");
    const file = (callInit(0).body as FormData).get("file") as File;
    expect(file.name).toBe("logo.png");
  });

  it("leaves the multipart Content-Type to the browser", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ url: "u", asset: "favicon" }));

    await configurationApi.uploadAsset("favicon", LOGO());

    expect(Object.keys(callHeaders(0)).map((h) => h.toLowerCase())).not.toContain("content-type");
    expect(callUrl(0)).toMatch(/\/assets\/favicon\/$/);
  });

  it("survives an expired access token: refreshed, then the same upload retried", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ detail: "Given token not valid for any token type" }, 401))
      .mockResolvedValueOnce(jsonResponse({ access: "new-token" }))
      .mockResolvedValueOnce(jsonResponse({ url: "u", asset: "logo" }));

    await expect(configurationApi.uploadAsset("logo", LOGO())).resolves.toEqual({ url: "u", asset: "logo" });

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(callUrl(1)).toMatch(/\/api\/auth\/refresh\/$/);
    expect(callHeaders(2).Authorization).toBe("Bearer new-token");
    expect(getAccessToken()).toBe("new-token");
  });

  it("reports the API's reason when the image is refused", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: "Use an image file (png, jpg, webp)." }, 400));

    const error = await configurationApi.uploadAsset("logo", LOGO()).catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 400, message: "Use an image file (png, jpg, webp)." });
  });

  it("gives up with the 401 when the session cannot be refreshed", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ detail: "expired" }, 401))
      .mockResolvedValueOnce(jsonResponse({ detail: "Refresh token revoked" }, 401));

    await expect(configurationApi.uploadAsset("logo", LOGO())).rejects.toMatchObject({ status: 401 });
  });
});