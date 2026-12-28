from django.contrib import admin

from .models import PromoCode


@admin.register(PromoCode)
class PromoCodeAdmin(admin.ModelAdmin):
    """Codes promotionnels (aussi gérables depuis l'administration du site : menu « Codes promo »)."""
    list_display = ("code", "school", "discount_type", "value", "audience", "valid_from", "valid_until", "max_uses", "is_active")
    list_filter = ("is_active", "discount_type", "audience", "school")
    search_fields = ("code", "description")
    filter_horizontal = ("plans",)
    readonly_fields = ("created_by", "created_at", "updated_at")
