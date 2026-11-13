import { apiClient } from "@/lib/api-client";
import type {
  BookingDetail,
  BookingListItem,
  BookingNote,
  BookingTimelineEvent,
  CreateBookingInput,
  CreateRevisionInput,
  CustomerDashboardData,
  CustomerRequirement,
  DeveloperDashboardData,
  NotificationEvent,
  ProjectAttachment,
  ProjectDelivery,
  ProjectMilestone,
  RevisionRequest,
  SubmitDeliveryInput,
} from "@/types/bookings";

interface PaginatedResponse<T> {
  count: number;
  next: string | null;
  previous: string | null;
  results: T[];
}

/**
 * Hands a downloaded file to the browser's "save" flow. A link click on
 * an object URL (rather than window.open or a bare href) is what lets
 * the browser keep the original filename — and it works for the
 * authenticated fetch()-then-blob path, where there is no URL the
 * browser could be pointed at directly.
 */
function triggerBrowserDownload(href: string, filename: string, revokeAfter: boolean): void {
  const link = document.createElement("a");
  link.href = href;
  link.download = filename;
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
  if (revokeAfter) {
    // Revoked on a later tick: some browsers read the object URL
    // asynchronously after click().
    setTimeout(() => URL.revokeObjectURL(href), 10_000);
  }
}

export const bookingsApi = {
  list: (params?: { status?: string; ordering?: string }) => {
    const query = params ? `?${new URLSearchParams(params as Record<string, string>)}` : "";
    return apiClient.get<PaginatedResponse<BookingListItem>>(`/api/bookings/${query}`);
  },

  detail: (id: string) => apiClient.get<BookingDetail>(`/api/bookings/${id}/`),

  create: (input: CreateBookingInput, idempotencyKey: string) =>
    apiClient.post<BookingDetail>("/api/bookings/", input, {
      headers: { "Idempotency-Key": idempotencyKey },
    }),

  cancel: (id: string, reason?: string) =>
    apiClient.post<BookingDetail>(`/api/bookings/${id}/cancel/`, { reason }),

  timeline: (id: string) =>
    apiClient.get<PaginatedResponse<BookingTimelineEvent>>(`/api/bookings/${id}/timeline/`),

  deleteAttachment: (bookingId: string, attachmentId: string) =>
    apiClient.delete<void>(`/api/bookings/${bookingId}/attachments/${attachmentId}/`),

  /** Multipart upload — goes through the shared authenticated client,
   * so an expired access token is refreshed and the upload retried like
   * any other request. */
  uploadAttachment: (bookingId: string, file: File) => {
    const formData = new FormData();
    formData.append("file", file);
    return apiClient.upload<ProjectAttachment>(`/api/bookings/${bookingId}/attachments/`, formData);
  },

  /**
   * Downloads an attachment through the authenticated API endpoint —
   * the only way to reach a file's contents; there is no public URL
   * for one. Local files arrive as bytes; cloud-stored files as a
   * short-lived link the browser is then pointed at.
   */
  async downloadAttachment(bookingId: string, attachmentId: string, filename: string): Promise<void> {
    const result = await apiClient.download(`/api/bookings/${bookingId}/attachments/${attachmentId}/download/`);
    if (result.kind === "url") {
      triggerBrowserDownload(result.url, filename, false);
    } else {
      triggerBrowserDownload(URL.createObjectURL(result.blob), filename, true);
    }
  },

  // ---- Part 5: dashboards ----

  customerDashboard: () => apiClient.get<CustomerDashboardData>("/api/bookings/dashboard/customer/"),
  developerDashboard: () => apiClient.get<DeveloperDashboardData>("/api/bookings/dashboard/developer/"),

  // ---- Part 5: developer project requests ----

  requests: (params?: { ordering?: string }) => {
    const query = params ? `?${new URLSearchParams(params as Record<string, string>)}` : "";
    return apiClient.get<PaginatedResponse<BookingDetail>>(`/api/bookings/requests/${query}`);
  },
  accept: (id: string) => apiClient.post<BookingDetail>(`/api/bookings/${id}/accept/`, {}),
  reject: (id: string, reason: string) =>
    apiClient.post<BookingDetail>(`/api/bookings/${id}/reject/`, { reason }),

  // ---- Part 5: assigned-developer project management ----

  start: (id: string) => apiClient.post<BookingDetail>(`/api/bookings/${id}/start/`, {}),
  markWaitingForCustomer: (id: string, note?: string) =>
    apiClient.post<BookingDetail>(`/api/bookings/${id}/mark-waiting-for-customer/`, { note }),
  markReady: (id: string, note?: string) =>
    apiClient.post<BookingDetail>(`/api/bookings/${id}/mark-ready/`, { note }),

  // ---- Part 5: milestones ----

  milestones: (id: string) => apiClient.get<ProjectMilestone[]>(`/api/bookings/${id}/milestones/`),
  updateMilestone: (id: string, milestoneId: number, isCompleted: boolean) =>
    apiClient.patch<ProjectMilestone>(`/api/bookings/${id}/milestones/${milestoneId}/`, {
      is_completed: isCompleted,
    }),

  // ---- Part 5: delivery ----

  getDelivery: (id: string) => apiClient.get<ProjectDelivery | null>(`/api/bookings/${id}/delivery/`),
  submitDelivery: (id: string, input: SubmitDeliveryInput) =>
    apiClient.post<ProjectDelivery>(`/api/bookings/${id}/delivery/`, input),
  acceptDelivery: (id: string) => apiClient.post<BookingDetail>(`/api/bookings/${id}/delivery/accept/`, {}),

  // ---- Part 5: revisions ----

  revisions: (id: string) => apiClient.get<RevisionRequest[]>(`/api/bookings/${id}/revisions/`),
  requestRevision: (id: string, input: CreateRevisionInput) =>
    apiClient.post<RevisionRequest>(`/api/bookings/${id}/revisions/`, input),

  // ---- Part 5: notifications ----

  notifications: () => apiClient.get<PaginatedResponse<NotificationEvent>>("/api/bookings/notifications/"),
  markNotificationRead: (id: number) =>
    apiClient.post<NotificationEvent>(`/api/bookings/notifications/${id}/read/`, {}),

  // ---- Part 5: notes and requirements ----

  notes: (id: string) => apiClient.get<BookingNote[]>(`/api/bookings/${id}/notes/`),
  addNote: (id: string, content: string, isInternal = false) =>
    apiClient.post<BookingNote>(`/api/bookings/${id}/notes/`, { content, is_internal: isInternal }),

  requirements: (id: string) => apiClient.get<CustomerRequirement[]>(`/api/bookings/${id}/requirements/`),
  addRequirement: (id: string, input: { title: string; description?: string; priority?: string }) =>
    apiClient.post<CustomerRequirement>(`/api/bookings/${id}/requirements/`, input),
};