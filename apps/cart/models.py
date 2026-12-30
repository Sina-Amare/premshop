from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from apps.core.formatting import to_persian_digits


class Cart(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, null=True, on_delete=models.CASCADE)
    session_key = models.CharField(  # noqa: DJ001 — account carts have no session owner.
        max_length=40, null=True, unique=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("سبد خرید")
        verbose_name_plural = _("سبدهای خرید")
        constraints = [
            models.CheckConstraint(
                condition=(Q(user__isnull=False) & Q(session_key__isnull=True))
                | (Q(user__isnull=True) & Q(session_key__isnull=False) & ~Q(session_key="")),
                name="cart_exactly_one_owner",
            )
        ]
        indexes = [
            models.Index(
                fields=["updated_at"], condition=Q(user__isnull=True), name="cart_guest_age"
            )
        ]

    def __str__(self) -> str:
        return f"{_('سبد خرید')} {to_persian_digits(self.pk)}"


class CartItem(models.Model):
    cart = models.ForeignKey(Cart, related_name="items", on_delete=models.CASCADE)
    # Only an order keeps a plan. A cart of a signed-in customer never ends, so it cannot.
    plan = models.ForeignKey("catalog.Plan", on_delete=models.CASCADE)
    quantity = models.PositiveSmallIntegerField(default=1)
    # A cart holds intentions: losing the mark loses nothing that placement does not re-check.
    renews = models.ForeignKey(
        "orders.OrderItem", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("ردیف سبد خرید")
        verbose_name_plural = _("ردیف‌های سبد خرید")
        constraints = [
            models.UniqueConstraint(fields=["cart", "plan"], name="cart_one_line_per_plan"),
            models.CheckConstraint(
                condition=Q(quantity__gte=1) & Q(quantity__lte=10), name="cart_quantity_1_to_10"
            ),
        ]

    def __str__(self) -> str:
        return f"{_('ردیف سبد خرید')} {to_persian_digits(self.pk)}"
