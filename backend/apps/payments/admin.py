from django.contrib import admin

from .models import Payment, PaymentEvent, PaymentOrder, PaymentTransaction, ProjectPriceSnapshot, Refund, WebhookEvent


class ReadOnlyAdminMixin:
    """The payment ledger is viewable here and never editable — the
    spec's "admin must NOT be able to edit historical financial
    transaction records directly". Enforced at the permission layer
    (not just by marking fields read-only): with no change permission
    Django renders a view-only page with no Save button and rejects a
    POST with 403, so a hand-crafted request can't write either. Every
    admin class in this module, inlines included, uses it."""

    def has_add_permission(self, request, *args, **kwargs):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class PaymentOrderInline(ReadOnlyAdminMixin, admin.TabularInline):
    """Read-only — see PaymentAdmin's docstring for why nothing in
    this app is editable from Django admin."""

    model = PaymentOrder
    extra = 0
    fields = ("razorpay_order_id", "amount", "currency", "status", "created_at")
    readonly_fields = fields
    can_delete = False


class PaymentEventInline(ReadOnlyAdminMixin, admin.TabularInline):
    model = PaymentEvent
    extra = 0
    fields = ("event_type", "description", "actor", "created_at")
    readonly_fields = fields
    can_delete = False
    ordering = ("-created_at",)


@admin.register(Payment)
class PaymentAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    """
    View-only (ReadOnlyAdminMixin: no add, change or delete) — per the
    spec's 'admin must NOT be able to edit historical financial
    transaction records directly'. This is a viewer onto the payment
    ledger, not an editor; the controlled actions an admin does have —
    checking a payment against Razorpay, signing off a payment marked for
    review — go through the admin payments API, each with its own audit
    event, not a raw field edit that would leave no record of why.
    """

    list_display = (
        "id", "booking", "customer", "phase", "amount", "currency", "status", "needs_review", "created_at", "captured_at",
    )
    list_filter = ("phase", "status", "needs_review", "currency")
    search_fields = ("id", "booking__website_name", "customer__username", "customer__email")
    autocomplete_fields = ["booking", "customer"]
    readonly_fields = [f.name for f in Payment._meta.fields]
    inlines = [PaymentOrderInline, PaymentEventInline]
    ordering = ("-created_at",)


class PaymentTransactionInline(ReadOnlyAdminMixin, admin.TabularInline):
    model = PaymentTransaction
    extra = 0
    fields = ("razorpay_payment_id", "status", "method", "verified_at", "captured_at")
    readonly_fields = fields
    can_delete = False


@admin.register(PaymentOrder)
class PaymentOrderAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("razorpay_order_id", "payment", "amount", "currency", "status", "created_at")
    list_filter = ("status", "currency")
    search_fields = ("razorpay_order_id", "receipt", "payment__id")
    readonly_fields = [f.name for f in PaymentOrder._meta.fields]
    inlines = [PaymentTransactionInline]
    ordering = ("-created_at",)


@admin.register(PaymentTransaction)
class PaymentTransactionAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("razorpay_payment_id", "payment_order", "status", "method", "captured_at")
    list_filter = ("status", "method")
    search_fields = ("razorpay_payment_id", "payment_order__razorpay_order_id")
    readonly_fields = [f.name for f in PaymentTransaction._meta.fields]
    ordering = ("-created_at",)


@admin.register(PaymentEvent)
class PaymentEventAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    """The audit trail itself — see PaymentEvent's model docstring.
    Naturally has no add permission (nothing should ever hand-author
    an audit entry) on top of the usual no-edit rule."""

    list_display = ("event_type", "payment", "actor", "description", "created_at")
    list_filter = ("event_type",)
    search_fields = ("description", "payment__id")
    readonly_fields = [f.name for f in PaymentEvent._meta.fields]
    ordering = ("-created_at",)


@admin.register(Refund)
class RefundAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("razorpay_refund_id", "payment_transaction", "amount", "status", "created_at", "processed_at")
    list_filter = ("status",)
    search_fields = ("razorpay_refund_id", "payment_transaction__razorpay_payment_id")
    readonly_fields = [f.name for f in Refund._meta.fields]
    ordering = ("-created_at",)


@admin.register(WebhookEvent)
class WebhookEventAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("event_type", "razorpay_event_id", "signature_verified", "processed", "created_at")
    list_filter = ("event_type", "signature_verified", "processed")
    search_fields = ("razorpay_event_id", "event_type")
    readonly_fields = [f.name for f in WebhookEvent._meta.fields]
    ordering = ("-created_at",)


@admin.register(ProjectPriceSnapshot)
class ProjectPriceSnapshotAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "booking", "package_name", "agreed_price", "advance_amount", "final_amount", "advance_percent", "currency",
        "snapshotted_at",
    )
    search_fields = ("booking__website_name", "booking__id", "package_name")
    # Every field, the terms included — a snapshot is the record of what
    # was agreed, and (see ProjectPriceSnapshot.save/delete) is frozen at
    # the model level as well as here.
    readonly_fields = [f.name for f in ProjectPriceSnapshot._meta.fields]
