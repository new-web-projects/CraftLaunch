export type Role = "ADMIN" | "DEVELOPER" | "CUSTOMER";

export interface Profile {
  profile_picture_url: string;
  phone: string;
  country: string;
  timezone: string;
  language: string;
}

export interface AuthUser {
  id: number;
  username: string;
  email: string;
  first_name: string;
  last_name: string;
  full_name: string;
  role: Role;
  is_email_verified: boolean;
  date_joined: string;
  profile: Profile;
}

export interface Session {
  id: number;
  user_agent: string;
  ip_address: string | null;
  created_at: string;
  last_seen_at: string;
  is_current: boolean;
}

export interface ApiErrorBody {
  detail?: string;
  code?: string;
  [field: string]: unknown;
}

/**
 * The human-readable message for an error response body. The API
 * reports a rule violation as {"detail": ["message"]} (a list — that is
 * what the services' validation errors serialize to) as often as
 * {"detail": "message"}, and a serializer rejecting a field as
 * {"field": ["message"]} with no `detail` at all. Reading only
 * `detail` as a string handled the first by accident and showed a
 * generic "Request failed" for the last.
 */
function messageFromBody(body: ApiErrorBody): string {
  const detail: unknown = body.detail;
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail)) {
    const messages = detail.filter((m): m is string => typeof m === "string");
    if (messages.length) return messages.join(" ");
  }
  for (const value of Object.values(body)) {
    if (Array.isArray(value) && typeof value[0] === "string") return value[0];
  }
  return "Request failed";
}

export class ApiError extends Error {
  status: number;
  code?: string;
  body: ApiErrorBody;

  constructor(status: number, body: ApiErrorBody) {
    super(messageFromBody(body));
    this.status = status;
    this.code = body.code;
    this.body = body;
  }
}