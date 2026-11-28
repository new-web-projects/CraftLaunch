from rest_framework import serializers

from apps.accounts.serializers import PublicUserSummarySerializer

from .models import Payment, PaymentEvent, PaymentOrder, PaymentTransaction, Refund, WebhookEvent
from .services import RazorpayClientFactory


def _transactions_newest_first(payment: Payment) -> list[PaymentTransaction]:
    """Every gateway attempt on a payment, newest first — read through the
    prefetch cache when the view loaded one, so a list of payments is not
    a query per row."""
    orders = sorted(payment.orders.all(), key=lambda o: (o.created_at, str(o.id)), reverse=True)
    transactions: list[PaymentTransaction] = []
    for order in orders:
        transactions.extend(sorted(order.transactions.all(), key=lambda t: (t.created_at, str(t.id)), reverse=True))
    return transactions


def _settling_transaction(payment: Payment) -> PaymentTransaction | None:
    """The transaction that carries this payment: the latest captured one,
    or — for a payment that never settled — the latest attempt."""
    transactions = _transactions_newest_first(payment)
    captured = [t for t in transactions if t.status == PaymentTransaction.Status.CAPTURED]
    return (captured or transactions or [None])[0]


class PaymentOrderResponseSerializer(serializers.ModelSerializer):
    """
    What the frontend gets back after creating an order — deliberately
    narrow. razorpay_key_id is the one secret-adjacent value included,
    and it's the *public* Key ID Razorpay Checkout needs client-side;
    razorpay_key_secret and the webhook secret are never serialized
    anywhere in this app.
    """

    payment_id = serializers.UUIDField(source="payment.id", read_only=True)
    phase = serializers.CharField(source="payment.phase", read_only=True)
    razorpay_key_id = serializers.SerializerMethodField()

    class Meta:
        model = PaymentOrder
        fields = [
            "id", "payment_id", "phase", "razorpay_order_id", "amount", "amount_paise",
            "currency", "status", "razorpay_key_id", "created_at",
        ]
        read_only_fields = fields

    def get_razorpay_key_id(self, obj):
        return RazorpayClientFactory.get_config().razorpay_key_id


class PaymentVerifySerializer(serializers.Serializer):
    """Input shape for the verify endpoints — exactly the three values
    Razorpay Checkout hands back to the frontend on success, and
    nothing else. The frontend cannot send a status or an amount here;
    every one of those is looked up server-side."""

    # Input only: nothing here is ever sent back out of this serializer.
    razorpay_order_id = serializers.CharField(max_length=64, write_only=True)
    razorpay_payment_id = serializers.CharField(max_length=64, write_only=True)
    razorpay_signature = serializers.CharField(max_length=255, write_only=True)


class PaymentSerializer(serializers.ModelSerializer):
    """The customer's (and an admin's) view of one payment phase.
    `is_paid` is the backend's own answer to "has this phase been paid
    for" (Payment.SETTLED_STATUSES) so the UI never keeps a status list
    of its own to decide that."""

    phase_display = serializers.CharField(source="get_phase_display", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    is_paid = serializers.BooleanField(source="is_settled", read_only=True)
    # The state the page shows (Due, Processing, Verification pending, Paid,
    # Failed, Cancelled, Reconciliation required, Refunded) — the backend's
    # decision from the payment's status; the page never maps a raw status
    # to a label of its own, and never says "Paid" unless this does.
    display_state = serializers.CharField(read_only=True)
    display_state_display = serializers.CharField(read_only=True)

    class Meta:
        model = Payment
        fields = [
            "id", "phase", "phase_display", "amount", "currency", "status", "status_display", "is_paid",
            "display_state", "display_state_display", "created_at", "updated_at", "captured_at", "failure_reason",
        ]
        read_only_fields = fields


class DeveloperPaymentStatusSerializer(serializers.ModelSerializer):
    """What an assigned developer may see of a payment: whether the
    phase is paid — "payment status information necessary for project
    operations", nothing more. No amount, no payment id, and above all
    no failure reason (what a bank told the customer is the customer's
    business)."""

    phase_display = serializers.CharField(source="get_phase_display", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    is_paid = serializers.BooleanField(source="is_settled", read_only=True)

    class Meta:
        model = Payment
        fields = ["phase", "phase_display", "status", "status_display", "is_paid", "captured_at"]
        read_only_fields = fields


class PaymentHistoryItemSerializer(serializers.ModelSerializer):
    """Customer-facing history row. `transaction_reference` is the
    Razorpay payment ID of the latest successful transaction only —
    safe to show (it's what a customer would quote to support), never
    a signature or any raw gateway response."""

    phase_display = serializers.CharField(source="get_phase_display", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    website_name = serializers.CharField(source="booking.website_name", read_only=True)
    booking_id = serializers.UUIDField(source="booking.id", read_only=True)
    is_paid = serializers.BooleanField(source="is_settled", read_only=True)
    display_state = serializers.CharField(read_only=True)
    display_state_display = serializers.CharField(read_only=True)
    transaction_reference = serializers.SerializerMethodField()

    class Meta:
        model = Payment
        fields = [
            "id", "booking_id", "website_name", "phase", "phase_display", "amount", "currency",
            "status", "status_display", "is_paid", "display_state", "display_state_display",
            "transaction_reference", "created_at", "captured_at",
        ]
        read_only_fields = fields

    def get_transaction_reference(self, payment):
        transaction_row = next(
            (t for t in _transactions_newest_first(payment) if t.status == PaymentTransaction.Status.CAPTURED), None
        )
        return transaction_row.razorpay_payment_id if transaction_row else None


class CustomerPaymentAttemptSerializer(serializers.ModelSerializer):
    """One order — one attempt at paying — as the customer who made it
    sees it. `payment_reference` is the Razorpay payment id of the
    captured payment on that order (what they would quote to support);
    never a signature, never a raw gateway response."""

    status_display = serializers.CharField(source="get_status_display", read_only=True)
    payment_reference = serializers.SerializerMethodField()

    class Meta:
        model = PaymentOrder
        fields = [
            "id", "razorpay_order_id", "amount", "currency", "status", "status_display", "payment_reference",
            "created_at",
        ]
        read_only_fields = fields

    def get_payment_reference(self, order):
        captured = [t for t in order.transactions.all() if t.status == PaymentTransaction.Status.CAPTURED]
        captured.sort(key=lambda t: (t.created_at, str(t.id)), reverse=True)
        return captured[0].razorpay_payment_id if captured else None


class CustomerRefundSerializer(serializers.ModelSerializer):
    """A refund on the customer's own payment: how much, and where it
    stands. Not Razorpay's refund id, not the reason an admin recorded."""

    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = Refund
        fields = ["id", "amount", "status", "status_display", "created_at", "processed_at"]
        read_only_fields = fields


class CustomerPaymentDetailSerializer(PaymentSerializer):
    """One of the customer's own payments in full: the same fields as the
    summary row, which project it belongs to, every attempt at paying it
    and any refunds. Everything here is the backend's; the page computes
    nothing."""

    booking_id = serializers.UUIDField(source="booking.id", read_only=True)
    website_name = serializers.CharField(source="booking.website_name", read_only=True)
    project_status = serializers.CharField(source="booking.status.label", read_only=True)
    attempts = serializers.SerializerMethodField()
    refunds = serializers.SerializerMethodField()

    class Meta(PaymentSerializer.Meta):
        fields = PaymentSerializer.Meta.fields + ["booking_id", "website_name", "project_status", "attempts", "refunds"]
        read_only_fields = fields

    def get_attempts(self, payment):
        orders = sorted(payment.orders.all(), key=lambda o: (o.created_at, str(o.id)), reverse=True)
        return CustomerPaymentAttemptSerializer(orders, many=True, context=self.context).data

    def get_refunds(self, payment):
        refunds = [
            refund
            for order in payment.orders.all()
            for transaction_row in order.transactions.all()
            for refund in transaction_row.refunds.all()
        ]
        refunds.sort(key=lambda r: (r.created_at, str(r.id)), reverse=True)
        return CustomerRefundSerializer(refunds, many=True, context=self.context).data


class ProjectPaymentSummarySerializer(serializers.Serializer):
    """Mirrors the dict shape of
    PaymentCalculationService.get_project_summary() exactly — this
    serializer exists purely to give that dict a documented, typed API
    response shape; it performs no calculation of its own."""

    booking_id = serializers.UUIDField()
    has_snapshot = serializers.BooleanField()
    total_amount = serializers.DecimalField(max_digits=10, decimal_places=2)
    currency = serializers.CharField()
    advance_amount = serializers.DecimalField(max_digits=10, decimal_places=2)
    final_amount = serializers.DecimalField(max_digits=10, decimal_places=2)
    advance_percent = serializers.IntegerField()
    final_percent = serializers.IntegerField()
    amount_paid = serializers.DecimalField(max_digits=10, decimal_places=2)
    amount_due = serializers.DecimalField(max_digits=10, decimal_places=2)
    overpaid_amount = serializers.DecimalField(max_digits=10, decimal_places=2)
    amount_refunded = serializers.DecimalField(max_digits=10, decimal_places=2)
    percent_paid = serializers.IntegerField()
    current_phase = serializers.CharField(allow_null=True)
    current_phase_display = serializers.CharField()
    advance_payment_id = serializers.UUIDField(allow_null=True)
    advance_payment_status = serializers.CharField(allow_null=True)
    final_payment_id = serializers.UUIDField(allow_null=True)
    final_payment_status = serializers.CharField(allow_null=True)
    is_advance_captured = serializers.BooleanField()
    is_final_captured = serializers.BooleanField()
    is_fully_paid = serializers.BooleanField()
    advance_state = serializers.CharField()
    advance_state_display = serializers.CharField()
    final_state = serializers.CharField()
    final_state_display = serializers.CharField()
    project_payment_status = serializers.CharField()
    project_payment_status_display = serializers.CharField()
    needs_review = serializers.BooleanField()
    work_eligible = serializers.BooleanField()
    completes_on_delivery = serializers.BooleanField()
    gateway_enabled = serializers.BooleanField()
    advance_can_pay = serializers.BooleanField()
    advance_blocked_reason = serializers.CharField(allow_null=True)
    final_can_pay = serializers.BooleanField()
    final_blocked_reason = serializers.CharField(allow_null=True)


class DeveloperPaymentSummarySerializer(serializers.Serializer):
    """The assigned developer's slice of the payment summary: which
    phases are paid, so they know whether work may start or a delivery
    may be accepted. No amounts, no payment ids, no gateway state."""

    booking_id = serializers.UUIDField()
    advance_payment_status = serializers.CharField(allow_null=True)
    final_payment_status = serializers.CharField(allow_null=True)
    is_advance_captured = serializers.BooleanField()
    is_final_captured = serializers.BooleanField()
    # Where the project's money stands, and whether work may begin — the
    # two things a developer needs. Nothing here says anything about
    # amounts, payment ids, failures or a review in progress.
    project_payment_status = serializers.CharField()
    project_payment_status_display = serializers.CharField()
    work_eligible = serializers.BooleanField()


# ---- Admin-facing (read-only, per "admin must NOT be able to edit
# historical financial transaction records directly") ----


class PaymentEventSerializer(serializers.ModelSerializer):
    actor = PublicUserSummarySerializer(read_only=True)
    event_type_display = serializers.CharField(source="get_event_type_display", read_only=True)
    # The foreign key's own column, not `payment.id`: reading the payment
    # object would cost a query per event in a list that spans payments
    # (the reconciliation overview's recent findings).
    payment_id = serializers.UUIDField(read_only=True, allow_null=True)

    class Meta:
        model = PaymentEvent
        fields = ["id", "payment_id", "event_type", "event_type_display", "actor", "description", "metadata", "created_at"]
        read_only_fields = fields


class RefundSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = Refund
        fields = ["id", "razorpay_refund_id", "amount", "status", "status_display", "reason", "created_at", "processed_at"]
        read_only_fields = fields


class PaymentTransactionSerializer(serializers.ModelSerializer):
    refunds = RefundSerializer(many=True, read_only=True)

    class Meta:
        model = PaymentTransaction
        fields = [
            "id", "razorpay_payment_id", "status", "method", "verified_at", "captured_at", "created_at", "refunds",
        ]
        read_only_fields = fields


class PaymentOrderSerializer(serializers.ModelSerializer):
    transactions = PaymentTransactionSerializer(many=True, read_only=True)

    class Meta:
        model = PaymentOrder
        fields = ["id", "razorpay_order_id", "amount", "currency", "receipt", "status", "created_at", "transactions"]
        read_only_fields = fields


class AdminPaymentSerializer(serializers.ModelSerializer):
    """Fuller shape for the admin panel — same model, more fields than
    the customer-facing PaymentSerializer, still nothing that isn't
    already safe (no signatures, no raw gateway payloads)."""

    phase_display = serializers.CharField(source="get_phase_display", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    customer = PublicUserSummarySerializer(read_only=True)
    website_name = serializers.CharField(source="booking.website_name", read_only=True)
    booking_id = serializers.UUIDField(source="booking.id", read_only=True)
    is_paid = serializers.BooleanField(source="is_settled", read_only=True)
    display_state = serializers.CharField(read_only=True)
    display_state_display = serializers.CharField(read_only=True)
    internal_transaction_id = serializers.SerializerMethodField()
    razorpay_order_id = serializers.SerializerMethodField()
    razorpay_payment_id = serializers.SerializerMethodField()
    orders = PaymentOrderSerializer(many=True, read_only=True)

    class Meta:
        model = Payment
        fields = [
            "id", "booking_id", "website_name", "customer", "phase", "phase_display", "amount", "currency",
            "status", "status_display", "is_paid", "display_state", "display_state_display",
            "failure_code", "failure_reason", "needs_review", "review_reason",
            "internal_transaction_id", "razorpay_order_id", "razorpay_payment_id",
            "created_at", "updated_at", "captured_at", "orders",
        ]
        read_only_fields = fields

    def get_internal_transaction_id(self, payment):
        transaction_row = _settling_transaction(payment)
        return str(transaction_row.id) if transaction_row else None

    def get_razorpay_order_id(self, payment):
        orders = sorted(payment.orders.all(), key=lambda o: (o.created_at, str(o.id)), reverse=True)
        return orders[0].razorpay_order_id if orders else None

    def get_razorpay_payment_id(self, payment):
        transaction_row = _settling_transaction(payment)
        return transaction_row.razorpay_payment_id if transaction_row else None


class AdminPaymentDetailSerializer(AdminPaymentSerializer):
    """One payment with its full audit trail — what the admin panel
    loads when a row is opened. Events live only here (not in the list)
    so the list stays light; both are read-only."""

    events = PaymentEventSerializer(many=True, read_only=True)

    class Meta(AdminPaymentSerializer.Meta):
        fields = AdminPaymentSerializer.Meta.fields + ["events"]
        read_only_fields = fields


class ReviewResolveSerializer(serializers.Serializer):
    """Input for closing a manual review: just the written outcome."""

    note = serializers.CharField(max_length=500, allow_blank=False, trim_whitespace=True)


class ReconciliationOverviewSerializer(serializers.Serializer):
    """The admin reconciliation panel's numbers: how many payments are
    waiting on a person, split by whether money was received and by
    phase, how many failed verification, when a check last ran, and the
    latest findings. Every figure is counted by the backend."""

    needs_review = serializers.IntegerField()
    needs_review_settled = serializers.IntegerField()
    needs_review_unsettled = serializers.IntegerField()
    needs_review_advance = serializers.IntegerField()
    needs_review_final = serializers.IntegerField()
    verification_failed = serializers.IntegerField()
    last_checked_at = serializers.DateTimeField(allow_null=True)
    recent_findings = PaymentEventSerializer(many=True)


class WebhookEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = WebhookEvent
        fields = [
            "id", "razorpay_event_id", "event_type", "signature_verified",
            "processed", "processed_at", "error_message", "created_at",
        ]
        read_only_fields = fields