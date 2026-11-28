from django.urls import path

from . import views

app_name = "payments"

urlpatterns = [
    # Advance payment
    path(
        "bookings/<uuid:pk>/advance/order/",
        views.AdvancePaymentOrderCreateView.as_view(),
        name="advance-order-create",
    ),
    path(
        "bookings/<uuid:pk>/advance/verify/",
        views.AdvancePaymentVerifyView.as_view(),
        name="advance-verify",
    ),
    path(
        "bookings/<uuid:pk>/advance/status/",
        views.AdvancePaymentStatusView.as_view(),
        name="advance-status",
    ),
    # Final payment
    path(
        "bookings/<uuid:pk>/final/order/",
        views.FinalPaymentOrderCreateView.as_view(),
        name="final-order-create",
    ),
    path(
        "bookings/<uuid:pk>/final/verify/",
        views.FinalPaymentVerifyView.as_view(),
        name="final-verify",
    ),
    path(
        "bookings/<uuid:pk>/final/status/",
        views.FinalPaymentStatusView.as_view(),
        name="final-status",
    ),
    # Cross-phase
    path("bookings/<uuid:pk>/summary/", views.ProjectPaymentSummaryView.as_view(), name="summary"),
    path("bookings/<uuid:pk>/refresh/", views.PaymentRefreshView.as_view(), name="refresh"),
    path("history/", views.PaymentHistoryView.as_view(), name="history"),
    path("history/<uuid:pk>/", views.PaymentHistoryDetailView.as_view(), name="history-detail"),
    # Admin
    path("admin/reconciliation/", views.AdminReconciliationOverviewView.as_view(), name="admin-reconciliation"),
    path("admin/payments/", views.AdminPaymentListView.as_view(), name="admin-payment-list"),
    path("admin/payments/<uuid:pk>/", views.AdminPaymentDetailView.as_view(), name="admin-payment-detail"),
    path(
        "admin/payments/<uuid:pk>/reconcile/",
        views.AdminPaymentReconcileView.as_view(),
        name="admin-payment-reconcile",
    ),
    path(
        "admin/payments/<uuid:pk>/resolve-review/",
        views.AdminPaymentResolveReviewView.as_view(),
        name="admin-payment-resolve-review",
    ),
    # Razorpay calls this directly — no auth, signature-verified internally.
    path("webhook/", views.RazorpayWebhookView.as_view(), name="webhook"),
]