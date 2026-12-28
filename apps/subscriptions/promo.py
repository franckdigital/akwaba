"""Codes promotionnels sur les offres : contrôle de validité et calcul de la réduction (règle unique, serveur)."""
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import PromoCode, SubscriptionOrder

INVALID = "Code promo invalide ou expiré."


def _error(message=INVALID):
    return ValidationError({"promo_code": message})


def find(code, school):
    """Code de l'auto-école en priorité, sinon code Akwaba valable partout (school vide)."""
    code = (code or "").strip().upper()
    if not code:
        return None
    qs = PromoCode.objects.filter(code=code).filter(Q(school=school) | Q(school__isnull=True))
    return qs.filter(school=school).first() or qs.filter(school__isnull=True).first()


def uses(promo, learner=None, organization=None):
    """Utilisations comptées : commandes payées uniquement (une commande abandonnée ne consomme pas le code)."""
    qs = SubscriptionOrder.objects.filter(promo_code=promo, status="paid")
    if learner is not None:
        qs = qs.filter(learner=learner)
    elif organization is not None:
        qs = qs.filter(organization=organization)
    return qs.count()


def discount_for(promo, amount):
    amount = Decimal(amount)
    if promo.discount_type == PromoCode.PERCENT:
        cut = (amount * Decimal(promo.value) / Decimal(100)).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    else:
        cut = Decimal(promo.value).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return max(Decimal(0), min(cut, amount))


def apply(code, plan, school, learner, organization, amount):
    """-> (code promo, réduction en FCFA). Lève une erreur claire si le code ne s'applique pas à cet achat."""
    promo = find(code, school)
    if promo is None or not promo.is_active:
        raise _error()
    t = timezone.localdate()
    if (promo.valid_from and t < promo.valid_from) or (promo.valid_until and t > promo.valid_until):
        raise _error()
    if plan.audience not in ("individual", "organization"):
        raise _error("Les codes promo ne s'appliquent pas à cette offre.")
    if promo.audience and promo.audience != plan.audience:
        raise _error("Ce code est réservé aux " + ("particuliers." if promo.audience == "individual" else "organisations."))
    if promo.plans.exists() and not promo.plans.filter(pk=plan.pk).exists():
        raise _error("Ce code ne s'applique pas à cette offre.")
    if promo.max_uses is not None and uses(promo) >= promo.max_uses:
        raise _error("Ce code a atteint son nombre maximum d'utilisations.")
    if promo.max_uses_per_customer is not None and uses(promo, learner, organization) >= promo.max_uses_per_customer:
        raise _error("Vous avez déjà utilisé ce code.")
    if Decimal(amount) <= 0:
        raise _error("Il n'y a rien à payer sur cette offre : le code est inutile.")
    return promo, discount_for(promo, amount)
