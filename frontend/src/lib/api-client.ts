import { ApiError, type ApiErrorBody } from "@/types/auth";

const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

// In-memory only — never localStorage/sessionStorage, so an XSS bug
// can't read it the way it could a stored token. Lost on full page
// reload by design; AuthProvider re-populates it via a silent refresh
// (the httpOnly cookie survives reloads even though this doesn't).
let accessToken: string | null = null;

export function getAccessToken(): string | null {
  return accessToken;
}

export function setAccessToken(token: string | null): void {
  accessToken = token;
}

let refreshInFlight: Promise<string | null> | null = null;

async function refreshAccessToken(): Promise<string | null> {
  // Coalesce concurrent 401s (e.g. several components fetching at once)
  // into a single refresh call instead of racing multiple rotations
  // against the same httpOnly cookie.
  if (!refreshInFlight) {
    refreshInFlight = fetch(`${API_URL}/api/auth/refresh/`, {
      method: "POST",
      credentials: "include",
    })
      .then(async (res) => {
        if (!res.ok) return null;
        const data = (await res.json()) as { access: string };
        setAccessToken(data.access);
        return data.access;
      })
      .catch(() => null)
      .finally(() => {
        refreshInFlight = null;
      });
  }
  return refreshInFlight;
}

interface RequestOptions extends Omit<RequestInit, "body"> {
  body?: unknown;
  skipAuthRetry?: boolean;
}

/**
 * The one place a request to the API is actually made: attaches the
 * in-memory Bearer token and the refresh cookie, and — on a 401 —
 * transparently refreshes the access token once and retries. JSON
 * calls, file uploads and file downloads all go through it, so every
 * kind of request survives an expired access token the same way (the
 * upload helper used to make its own bare fetch and just failed with
 * "Upload failed" once the short-lived token had expired).
 *
 * `init.body` here is a ready-made BodyInit (string or FormData) —
 * JSON stringification belongs to request() below, not to this layer.
 */
async function authedFetch(
  path: string,
  init: Omit<RequestInit, "headers"> & { headers?: Record<string, string>; skipAuthRetry?: boolean } = {},
): Promise<Response> {
  const { skipAuthRetry, headers, ...rest } = init;

  const doFetch = () =>
    fetch(`${API_URL}${path}`, {
      ...rest,
      credentials: "include",
      headers: {
        ...(accessToken ? { Authorization: `Bearer ${accessToken}` } : {}),
        ...headers,
      },
    });

  let response = await doFetch();

  if (response.status === 401 && !skipAuthRetry) {
    const newToken = await refreshAccessToken();
    if (newToken) {
      response = await doFetch();
    }
  }
  return response;
}

async function readJsonBody(response: Response): Promise<unknown> {
  const isJson = response.headers.get("content-type")?.includes("application/json");
  return isJson ? response.json().catch(() => undefined) : undefined;
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { body, skipAuthRetry, headers, ...rest } = options;

  const response = await authedFetch(path, {
    ...rest,
    skipAuthRetry,
    headers: {
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
      ...(headers as Record<string, string> | undefined),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });

  if (response.status === 204) {
    return undefined as T;
  }

  const data = await readJsonBody(response);

  if (!response.ok) {
    throw new ApiError(response.status, (data as ApiErrorBody) ?? { detail: response.statusText });
  }

  return data as T;
}

/**
 * multipart/form-data upload. No Content-Type header is set on
 * purpose — the browser must add it itself, with the boundary.
 */
async function upload<T>(path: string, formData: FormData): Promise<T> {
  const response = await authedFetch(path, { method: "POST", body: formData });
  const data = await readJsonBody(response);
  if (!response.ok) {
    throw new ApiError(response.status, (data as ApiErrorBody) ?? { detail: response.statusText });
  }
  return data as T;
}

/**
 * What an authenticated file-download endpoint hands back: the bytes
 * themselves (the API streams local files), or — for cloud-stored
 * files — a short-lived URL to navigate to. The two are told apart by
 * Content-Disposition, which the API only sets on a streamed file, so
 * a file that merely *is* JSON can't be mistaken for a URL response.
 */
export type DownloadResult = { kind: "file"; blob: Blob } | { kind: "url"; url: string };

async function download(path: string): Promise<DownloadResult> {
  const response = await authedFetch(path, { method: "GET" });

  if (!response.ok) {
    const data = await readJsonBody(response);
    throw new ApiError(response.status, (data as ApiErrorBody) ?? { detail: response.statusText });
  }

  const isStreamedFile = response.headers.has("content-disposition");
  if (!isStreamedFile && response.headers.get("content-type")?.includes("application/json")) {
    // Read a copy: if this turns out not to hold a link after all, the
    // original body is still unread and can be handed back as the file
    // (a body can only be consumed once).
    const data = (await response.clone().json().catch(() => undefined)) as { url?: unknown } | undefined;
    if (typeof data?.url === "string") return { kind: "url", url: data.url };
  }
  return { kind: "file", blob: await response.blob() };
}

export const apiClient = {
  get: <T>(path: string, options?: RequestOptions) => request<T>(path, { ...options, method: "GET" }),
  post: <T>(path: string, body?: unknown, options?: RequestOptions) =>
    request<T>(path, { ...options, method: "POST", body }),
  patch: <T>(path: string, body?: unknown, options?: RequestOptions) =>
    request<T>(path, { ...options, method: "PATCH", body }),
  delete: <T>(path: string, options?: RequestOptions) => request<T>(path, { ...options, method: "DELETE" }),
  upload,
  download,
};