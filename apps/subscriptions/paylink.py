"""Lien de paiement sécurisé d'un devis particulier, utilisable sans se connecter.

Envoyé par e-mail / WhatsApp avec le devis (et renvoyable par le secrétariat). Il ouvre une page qui ne permet
qu'une chose : régler CE devis (offre liée, prix du devis, code promo éventuel) par CinetPay. Il ne donne accès ni
au compte, ni aux cours. Il est signé (infalsifiable), expire, et devient inutile une fois le devis réglé ou si son
prix change. Les applications mobiles n'affichent jamais ce lien (règles des stores) : il circule hors application.
"""
from django.conf import settings
from django.core import signing
from django.db.models import Q

SALT = "akwaba.paylink.quote"
MAX_AGE = 30 * 24 * 3600          # 30 jours ; les relances en génèrent un nouveau


class LinkError(Exception):
    pass


def make_token(quote):
    return signing.dumps({"q": quote.pk, "p": int(quote.price)}, salt=SALT, compress=True)


def url_for(quote):
    return f"{settings.PUBLIC_WEB_URL.rstrip('/')}/payer/{make_token(quote)}"


def resolve(token):
    from apps.admissions.models import IndividualQuote
    try:
        data = signing.loads(token, salt=SALT, max_age=MAX_AGE)
    except signing.SignatureExpired:
        raise LinkError("Ce lien de paiement a expiré. Demandez un nouveau lien au secrétariat.")
    except signing.BadSignature:
        raise LinkError("Lien de paiement invalide.")
    quote = IndividualQuote.objects.select_related("learner__user", "school").filter(pk=data.get("q")).first()
    if quote is None:
        raise LinkError("Lien de paiement invalide.")
    if int(quote.price) != data.get("p"):
        raise LinkError("Le montant de votre devis a changé : utilisez le dernier lien reçu ou contactez le secrétariat.")
    return quote


def plan_for(quote):
    """Offre (plan) à régler pour ce devis : celle de l'auto-école en priorité, sinon une offre Akwaba."""
    from apps.schools.models import Plan
    qs = Plan.objects.filter(audience="individual", linked_offer=quote.offer, is_active=True).filter(
        Q(school=quote.school) | Q(school__isnull=True)).order_by("sort_order", "pk")
    plans = [p for p in qs if p.is_on_sale]
    return next((p for p in plans if p.school_id == quote.school_id), None) or (plans[0] if plans else None)
