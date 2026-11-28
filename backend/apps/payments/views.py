from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from rest_framework import filters, generics, status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from apps.accounts.models import Role
from apps.accounts.permissions import IsAdminRole, IsCustomer
from apps.bookings.models import Booking

from .models import Payment
from .serializers import (
    AdminPaymentDetailSerializer,
    AdminPaymentSerializer,
    CustomerPaymentDetailSerializer,
    DeveloperPaymentStatusSerializer,
    DeveloperPaymentSummarySerializer,
    PaymentHistoryItemSerializer,
    PaymentOrderResponseSerializer,
    PaymentSerializer,
    PaymentVerifySerializer,
    ProjectPaymentSummarySerializer,
    ReconciliationOverviewSerializer,
    ReviewResolveSerializer,
)
from .services import (
    PaymentCalculationService,
    PaymentOrderService,
    PaymentRefreshService,
    PaymentVerificationService,
    ReconciliationService,
    WebhookService,
)


def _django_validation_to_drf(exc: DjangoValidationError) -> DRFValidationError:
    return DRFValidationError({"detail": exc.messages if hasattr(exc, "messages") else str(exc)})


class PaymentActionThrottle(SimpleRateThrottle):
    """Order creation and verification hit Razorpay's API and touch
    money — worth a tighter, dedicated rate independent of the global
    anon/user throttle, the same reasoning behind
    apps.accounts.throttling.LoginRateThrottle. Keyed by user, since
    every endpoint this applies to requires authentication."""

    scope = "payment_action"

    def get_cache_key(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


class PaymentRefreshThrottle(SimpleRateThrottle):
    """"Check my payment again" calls Razorpay's API on the customer's
    behalf, and the page polls it while a payment is pending — so it
    gets a rate of its own: generous enough for a bounded poll plus a
    few manual taps, low enough that one account can't use it to hammer
    the gateway. Keyed by user (the endpoint requires authentication)."""

    scope = "payment_refresh"

    def get_cache_key(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


class PaymentWebhookThrottle(SimpleRateThrottle):
    """Razorpay's webhook is called by Razorpay's servers with no
    session or JWT, so it can't be keyed by user — it is keyed by the
    caller's address. It gets its own scope because the global
    anonymous limit (100/hour) is sized for people browsing: a busy
    day's real events (each payment fires several — authorized,
    captured, order.paid) would be refused, and a refused delivery only
    shows up later, when Razorpay retries. The dedicated rate is far
    above anything Razorpay sends, and low enough to bound a flood of
    forged deliveries, each of which writes audit rows."""

    scope = "payment_webhook"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


def _sees_financial_detail(user) -> bool:
    """Customers (their own bookings — Booking.objects.for_user already
    scopes that) and admins see amounts, payment ids and failure
    reasons. A developer assigned to the project sees only the paid /
    unpaid status they need to run it — "developers may only see the
    payment status information necessary for project operations". An
    allow-list rather than "not a developer", so a role added later
    starts out seeing less, not more."""
    return user.role in (Role.CUSTOMER, Role.ADMIN)


def _get_booking_for_customer(request, pk):
    return generics.get_object_or_404(Booking.objects.for_user(request.user), pk=pk)


class PaymentOrderCreateView(APIView):
    """POST /api/payments/bookings/<uuid>/{advance,final}/order/ — the
    `phase` class attribute is set per concrete subclass below; both
    share every check via PaymentOrderService.create_order, so the
    validation logic exists exactly once."""

    permission_classes = [IsAuthenticated, IsCustomer]
    throttle_classes = [PaymentActionThrottle]
    phase: str = ""

    def post(self, request, pk):
        booking = _get_booking_for_customer(request, pk)
        try:
            order = PaymentOrderService.create_order(booking, phase=self.phase, customer=request.user)
        except DjangoValidationError as exc:
            raise _django_validation_to_drf(exc)
        return Response(PaymentOrderResponseSerializer(order).data, status=status.HTTP_201_CREATED)


class AdvancePaymentOrderCreateView(PaymentOrderCreateView):
    phase = Payment.Phase.ADVANCE_PAYMENT


class FinalPaymentOrderCreateView(PaymentOrderCreateView):
    phase = Payment.Phase.FINAL_PAYMENT


class PaymentVerifyView(APIView):
    """POST /api/payments/bookings/<uuid>/{advance,final}/verify/ —
    the only path by which a Payment can reach CAPTURED from a
    frontend-initiated request. See
    PaymentVerificationService.verify_payment for the actual checks;
    this view's job is just auth/lookup/serialization around it."""

    permission_classes = [IsAuthenticated, IsCustomer]
    throttle_classes = [PaymentActionThrottle]
    phase: str = ""

    def post(self, request, pk):
        booking = _get_booking_for_customer(request, pk)
        serializer = PaymentVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        payment = generics.get_object_or_404(Payment, booking=booking, phase=self.phase)
        payment_order = payment.orders.filter(razorpay_order_id=data["razorpay_order_id"]).first()
        if payment_order is None:
            return Response({"detail": "Payment order not found for this booking."}, status=status.HTTP_404_NOT_FOUND)

        try:
            PaymentVerificationService.verify_payment(
                payment_order.id,
                razorpay_order_id=data["razorpay_order_id"],
                razorpay_payment_id=data["razorpay_payment_id"],
                razorpay_signature=data["razorpay_signature"],
                customer=request.user,
            )
        except DjangoValidationError as exc:
            raise _django_validation_to_drf(exc)

        payment.refresh_from_db()
        return Response(PaymentSerializer(payment).data, status=status.HTTP_200_OK)


class AdvancePaymentVerifyView(PaymentVerifyView):
    phase = Payment.Phase.ADVANCE_PAYMENT


class FinalPaymentVerifyView(PaymentVerifyView):
    phase = Payment.Phase.FINAL_PAYMENT


class PaymentStatusView(APIView):
    """GET /api/payments/bookings/<uuid>/{advance,final}/status/ —
    lightweight polling target for 'payment completed but frontend
    disconnected' / 'verification response delayed': the frontend can
    hit this on a timer without re-running the full summary
    calculation. Booking.objects.for_user() already scopes correctly
    (customer's own bookings, developer's assigned ones, everything
    for admin) — see ProjectPaymentSummaryView's docstring for why
    that's sufficient without a separate object-permission check."""

    permission_classes = [IsAuthenticated]
    phase: str = ""

    def get(self, request, pk):
        booking = generics.get_object_or_404(Booking.objects.for_user(request.user), pk=pk)
        payment = Payment.objects.filter(booking=booking, phase=self.phase).first()
        if payment is None:
            return Response(None, status=status.HTTP_200_OK)
        serializer_class = PaymentSerializer if _sees_financial_detail(request.user) else DeveloperPaymentStatusSerializer
        return Response(serializer_class(payment).data)


class AdvancePaymentStatusView(PaymentStatusView):
    phase = Payment.Phase.ADVANCE_PAYMENT


class FinalPaymentStatusView(PaymentStatusView):
    phase = Payment.Phase.FINAL_PAYMENT


class ProjectPaymentSummaryView(APIView):
    """GET /api/payments/bookings/<uuid>/summary/ — the one response
    the payment summary / advance / final pages actually render from.
    Every number in it comes straight from
    PaymentCalculationService.get_project_summary(); nothing here is
    computed in this view or expected to be recomputed by the
    frontend.

    Booking.objects.for_user() already returns exactly the right set
    for read access — a customer's own bookings, a developer's
    assigned ones, or everything for an admin — so there's no separate
    object-permission check layered on top here; it would just repeat
    the same scoping for_user() already enforces.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        booking = generics.get_object_or_404(Booking.objects.for_user(request.user), pk=pk)
        # `viewer` makes the can-pay answers account for who is asking:
        # an admin looking at someone's project is told "not payable"
        # (with why) instead of being offered a Pay button that would 403.
        summary = PaymentCalculationService.get_project_summary(booking, viewer=request.user)
        serializer_class = (
            ProjectPaymentSummarySerializer if _sees_financial_detail(request.user) else DeveloperPaymentSummarySerializer
        )
        return Response(serializer_class(summary).data)


class PaymentRefreshView(APIView):
    """POST /api/payments/bookings/<uuid>/refresh/ — "check my payment
    again", for the customer whose browser lost the thread (closed tab,
    dropped connection, a webhook running late).

    The request carries nothing: the backend asks Razorpay what happened
    to this project's unfinished payments and records it through the same
    path the webhook uses. The response is what the page needs to redraw
    — the outcome of the check and the project's fresh payment summary —
    so there is no second request, and no way for the page to decide the
    outcome itself. Customer only, and only for their own bookings
    (Booking.objects.for_user scopes it; anyone else gets a 404)."""

    permission_classes = [IsAuthenticated, IsCustomer]
    throttle_classes = [PaymentRefreshThrottle]

    def post(self, request, pk):
        booking = _get_booking_for_customer(request, pk)
        result = PaymentRefreshService.refresh(booking, customer=request.user)
        # The refresh may have settled a payment and completed the
        # project; the summary is built from the booking as it is now.
        booking.refresh_from_db()
        summary = PaymentCalculationService.get_project_summary(booking, viewer=request.user)
        return Response({"result": result, "summary": ProjectPaymentSummarySerializer(summary).data})


class PaymentHistoryView(generics.ListAPIView):
    """GET /api/payments/history/ — every payment across every
    booking the requesting customer has ever made. Scoped strictly to
    request.user with no ID parameter anywhere on this endpoint, so
    there's no URL a customer could edit to see anyone else's
    payments."""

    permission_classes = [IsAuthenticated, IsCustomer]
    serializer_class = PaymentHistoryItemSerializer

    def get_queryset(self):
        return (
            Payment.objects.filter(customer=self.request.user)
            .select_related("booking")
            .prefetch_related("orders__transactions")
        )


class PaymentHistoryDetailView(generics.RetrieveAPIView):
    """GET /api/payments/history/<uuid>/ — one of the customer's own
    payments in full: its state, every attempt at paying it, any refunds.
    The queryset is filtered to request.user *before* the lookup, so
    another customer's payment id is simply a 404 — indistinguishable
    from an id that doesn't exist."""

    permission_classes = [IsAuthenticated, IsCustomer]
    serializer_class = CustomerPaymentDetailSerializer

    def get_queryset(self):
        return (
            Payment.objects.filter(customer=self.request.user)
            .select_related("booking", "booking__status")
            .prefetch_related("orders__transactions__refunds")
        )


@method_decorator(csrf_exempt, name="dispatch")
class RazorpayWebhookView(APIView):
    """
    POST /api/payments/webhook/ — Razorpay calls this directly, with
    no session, no cookie, and no JWT, so authentication is
    intentionally empty here (the *webhook signature* is the auth —
    see WebhookService.process_webhook) rather than DRF's normal
    authentication classes, and csrf_exempt is required for the same
    reason any server-to-server webhook endpoint needs it: there is no
    Django session/CSRF cookie in play for Razorpay's servers to echo
    back.

    Reads request.body (raw bytes) rather than request.data
    specifically because webhook signature verification is over the
    *exact bytes* Razorpay sent — re-serializing DRF's parsed JSON
    before hashing would silently break every signature (key
    ordering, whitespace) even for a completely legitimate webhook.
    """

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [PaymentWebhookThrottle]

    def post(self, request):
        signature = request.headers.get("X-Razorpay-Signature", "")
        event_id = request.headers.get("X-Razorpay-Event-Id", "")
        try:
            raw_body = request.body.decode("utf-8")
        except UnicodeDecodeError:
            # Razorpay sends UTF-8 JSON, always. Anything else is not
            # from Razorpay (and could never carry a valid signature) —
            # a 400, not the unhandled 500 an open endpoint must not
            # give strangers.
            raise DRFValidationError({"detail": ["The request body must be UTF-8 text."]})

        try:
            WebhookService.process_webhook(raw_body=raw_body, signature=signature, event_id=event_id)
        except DjangoValidationError as exc:
            # Razorpay counts any non-2xx as a failed delivery: it retries
            # for 24 hours and then disables a webhook that keeps failing,
            # emailing the Dashboard's alert address. That is the outcome
            # we want for "signature verification failed" or "no event
            # id" on a genuine delivery — it means this server's webhook
            # secret does not match the Dashboard's, which somebody needs
            # to be told about. A forged request gets the same 400 and
            # changes nothing.
            raise _django_validation_to_drf(exc)

        # Razorpay requires a 2xx within 5 seconds or it queues a
        # retry — this response carries no data because none is
        # needed for that contract.
        return Response({"status": "ok"}, status=status.HTTP_200_OK)


# =====================================================================
# Admin payment foundation — read-only, matching admin.py's own "admin
# must NOT be able to edit historical financial transaction records
# directly". Full drill-down (individual PaymentOrder/PaymentTransaction/
# PaymentEvent/Refund/WebhookEvent rows) is already available via
# Django admin (apps/payments/admin.py, also fully read-only); this
# endpoint backs the frontend admin panel's own at-a-glance Payments
# list rather than duplicating that full detail view as custom React.
# =====================================================================


# What an administrator means by the outcome chips on the payments page,
# as filters on the records. `phase` (advance / final) is its own
# parameter and combines with any of these.
ADMIN_OUTCOME_FILTERS = {
    "successful": Q(status__in=sorted(Payment.SETTLED_STATUSES)),
    "failed": Q(status=Payment.Status.FAILED),
    "pending": Q(status__in=[Payment.Status.PENDING, Payment.Status.AUTHORIZED]),
    "verification_failed": Q(status=Payment.Status.VERIFICATION_FAILED),
    "reconciliation_required": Q(needs_review=True),
}


class AdminPaymentListView(generics.ListAPIView):
    """GET /api/payments/admin/payments/ — read-only. Filters (all
    optional, all combinable): `status` (one or more raw statuses),
    `phase`, `outcome` (successful, failed, pending, verification_failed,
    reconciliation_required) and `needs_review`."""

    permission_classes = [IsAuthenticated, IsAdminRole]
    serializer_class = AdminPaymentSerializer
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ["created_at", "amount", "captured_at"]
    ordering = ["-created_at"]

    def get_queryset(self):
        qs = Payment.objects.select_related("booking", "customer").prefetch_related("orders__transactions__refunds")
        status_param = self.request.query_params.get("status")
        if status_param:
            qs = qs.filter(status__in=status_param.split(","))
        phase_param = self.request.query_params.get("phase")
        if phase_param:
            qs = qs.filter(phase=phase_param)
        outcome_param = self.request.query_params.get("outcome")
        if outcome_param:
            outcome_filter = ADMIN_OUTCOME_FILTERS.get(outcome_param)
            if outcome_filter is None:
                raise DRFValidationError(
                    {"outcome": [f"Unknown outcome. Use one of: {', '.join(sorted(ADMIN_OUTCOME_FILTERS))}."]}
                )
            qs = qs.filter(outcome_filter)
        if self.request.query_params.get("needs_review", "").lower() in ("1", "true", "yes"):
            qs = qs.filter(needs_review=True)
        return qs


def _admin_payment_detail_queryset():
    return Payment.objects.select_related("booking", "customer").prefetch_related(
        "orders__transactions__refunds", "events__actor"
    )


class AdminPaymentDetailView(generics.RetrieveAPIView):
    """GET /api/payments/admin/payments/<uuid>/ — one payment with its
    orders, transactions, refunds and full audit trail. Read-only."""

    permission_classes = [IsAuthenticated, IsAdminRole]
    serializer_class = AdminPaymentDetailSerializer
    queryset = _admin_payment_detail_queryset()


class AdminReconciliationOverviewView(APIView):
    """GET /api/payments/admin/reconciliation/ — what is waiting on a
    person, how much of it involves money already received, and the
    latest findings. Read-only; every figure is counted here, from the
    records."""

    permission_classes = [IsAuthenticated, IsAdminRole]

    def get(self, request):
        return Response(ReconciliationOverviewSerializer(ReconciliationService.overview()).data)


class AdminPaymentReconcileView(APIView):
    """POST /api/payments/admin/payments/<uuid>/reconcile/ — "check this
    payment against Razorpay". A controlled administrative action, not
    an edit: ReconciliationService only ever *records* what it finds (an
    audit event, and the manual-review marker on a mismatch), it never
    rewrites a status or an amount. Calls Razorpay's API, so it shares
    the payment-action throttle."""

    permission_classes = [IsAuthenticated, IsAdminRole]
    throttle_classes = [PaymentActionThrottle]

    def post(self, request, pk):
        payment = generics.get_object_or_404(Payment, pk=pk)
        try:
            result = ReconciliationService.reconcile(payment, actor=request.user)
        except DjangoValidationError as exc:
            raise _django_validation_to_drf(exc)
        payment = generics.get_object_or_404(_admin_payment_detail_queryset(), pk=pk)
        return Response({"result": result, "payment": AdminPaymentDetailSerializer(payment).data})


class AdminPaymentResolveReviewView(APIView):
    """POST /api/payments/admin/payments/<uuid>/resolve-review/ — an
    admin signing off a payment that was marked for manual review. The
    written note is required and goes into the audit trail with the
    admin's identity; nothing financial changes."""

    permission_classes = [IsAuthenticated, IsAdminRole]

    def post(self, request, pk):
        payment = generics.get_object_or_404(Payment, pk=pk)
        serializer = ReviewResolveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            ReconciliationService.resolve_review(payment, admin=request.user, note=serializer.validated_data["note"])
        except DjangoValidationError as exc:
            raise _django_validation_to_drf(exc)
        payment = generics.get_object_or_404(_admin_payment_detail_queryset(), pk=pk)
        return Response(AdminPaymentDetailSerializer(payment).data)
