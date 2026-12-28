from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.notify import notify
from apps.core.permissions import AKWABA_ADMIN, DIRECTOR, LEARNER, ORG_ADMIN, SCHOOL_ROLES
from apps.schools.models import Plan, School, Subscription

from . import providers
from .models import LearnerSubscription, OrganizationSubscription, SubscriptionOrder

FEATURES = {"quizzes": "includes_quizzes", "exams": "includes_exams", "courses": "includes_courses"}


def today():
    return timezone.localdate()


def as_list(data, key):
    """Liste depuis du JSON ou un formulaire multipart (valeurs répétées)."""
    if hasattr(data, "getlist"):
        return [v for v in data.getlist(key) if v not in ("", None)]
    v = data.get(key) or []
    return v if isinstance(v, list) else [v]


# --------------------------------------------------------------------------- tarification
RECYCLING_ITEM_KIND = {"theory_refresh": "module", "practical_refresh": "package"}


def recycling_items_for(plan, recycling_item_ids, school_id=None):
    """Résout la sélection à la carte (modules/packages du catalogue RecyclingItem) pour un des 2 plans de
    recyclage. Renvoie [] si le plan n'est pas concerné ou si aucun id n'est fourni (= achat du pack complet,
    comportement inchangé). Si des ids sont fournis mais qu'aucun n'est valide, lève une erreur explicite plutôt
    que de laisser facturer 0 FCFA en silence."""
    kind = RECYCLING_ITEM_KIND.get(plan.linked_offer)
    if not kind or not recycling_item_ids:
        return []
    from apps.admissions.models import RecyclingItem
    qs = RecyclingItem.objects.filter(pk__in=recycling_item_ids, kind=kind, is_active=True)
    school_id = plan.school_id or school_id    # plan rattaché à une auto-école (cas normal), sinon celle de l'achat
    if school_id:
        qs = qs.filter(school_id=school_id)
    items = list(qs)
    if not items:
        raise ValidationError({"recycling_items": "Aucun des éléments sélectionnés n'est valide pour ce plan."})
    return items


def current_learner_coverage(learner):
    """Abonnement qui couvre aujourd'hui l'apprenant — le sien, sinon celui de l'organisation sur sa cohorte — ou None.
    Règle « un seul abonnement actif à la fois » : tant qu'il existe, aucune autre souscription n'est possible."""
    t = today()
    current = LearnerSubscription.objects.filter(learner=learner, status="active", start_date__lte=t,
                                                 end_date__gte=t).select_related("plan").order_by("-end_date").first()
    if current is None and learner.cohort_id:
        current = OrganizationSubscription.objects.filter(cohorts=learner.cohort_id, status="active", start_date__lte=t,
                                                          end_date__gte=t).select_related("plan").order_by("-end_date").first()
    return current


def quote_for_plan(learner, plan):
    """Devis validé qu'un abonnement à ce plan vient régler — uniquement nouveau permis / extension, dont le prix
    dépend des catégories (grille par catégorie) ou d'une négociation, et pas du tarif unique du plan. None sinon :
    le prix du plan s'applique (recyclages compris, qui ont leur propre achat à la carte)."""
    from apps.admissions.models import PRICED_BY_CATEGORY_OFFERS, IndividualQuote
    if learner is None or plan.audience != "individual" or plan.linked_offer not in PRICED_BY_CATEGORY_OFFERS:
        return None
    quote = IndividualQuote.objects.filter(learner=learner, offer=plan.linked_offer,
                                           status__in=("approved", "quoted", "accepted")).order_by("-created_at").first()
    return quote if quote is not None and quote.price > 0 else None


def recycling_catalogue(plan, school_id=None):
    """Modules (recyclage théorique) ou forfaits de séances (recyclage pratique) actifs proposés pour ce plan."""
    kind = RECYCLING_ITEM_KIND.get(plan.linked_offer)
    if not kind:
        return []
    from apps.admissions.models import RecyclingItem
    qs = RecyclingItem.objects.filter(kind=kind, is_active=True)
    school_id = plan.school_id or school_id          # plan Akwaba (sans auto-école) : catalogue de l'auto-école de l'achat
    if school_id:
        qs = qs.filter(school_id=school_id)
    return list(qs)


def recycling_selection_price(plan, items):
    """Prix d'une sélection de modules / forfaits sur un plan de recyclage (règle unique web, mobile, serveur) :

    - particulier : somme des éléments cochés ; s'il a TOUT coché, le prix du plan s'applique comme prix du
      « pack complet » lorsqu'il est inférieur à cette somme (remise pack) ;
    - organisation : le prix négocié du plan couvre le pack complet ; une sélection partielle le réduit au
      prorata de la valeur des éléments retirés (le prix d'une place supplémentaire suit la même proportion).
    Renvoie (prix de base, ratio appliqué aux places supplémentaires)."""
    total = sum((Decimal(i.price) for i in items), Decimal(0))
    catalogue = recycling_catalogue(plan, items[0].school_id if items else None)
    full =sum((Decimal(i.price) for i in catalogue), Decimal(0))
    is_full = {i.pk for i in items} >= {i.pk for i in catalogue}
    if plan.audience == "organization":
        if is_full or not full:
            return Decimal(plan.price), Decimal(1)
        ratio = total / full
        return (Decimal(plan.price) * ratio).quantize(Decimal(1)), ratio
    if is_full and 0 < Decimal(plan.price) < total:
        return Decimal(plan.price), Decimal(1)
    return total, Decimal(1)


def price_for(plan, extra_seats=0, recycling_item_ids=None):
    """Prix d'une commande : prix du plan + places supplémentaires (organisations uniquement) — ou, pour un achat
    à la carte sur un plan de recyclage, prix de la sélection (cf. recycling_selection_price)."""
    items = recycling_items_for(plan, recycling_item_ids)
    extra_unit = Decimal(plan.extra_beneficiary_price) if plan.audience == "organization" else Decimal(0)
    if items:
        base, ratio = recycling_selection_price(plan, items)
        return base + (extra_unit * ratio).quantize(Decimal(1)) * extra_seats
    return Decimal(plan.price) + extra_unit * extra_seats


def seats_used(sub):
    from apps.learners.models import Learner
    return Learner.objects.filter(cohort__in=sub.cohorts.all()).count()


def check_cohort_seat(cohort, learner=None):
    """Refuse d'ajouter un bénéficiaire à une cohorte couverte dont toutes les places sont prises."""
    if cohort is None:
        return
    from apps.learners.models import Learner
    for sub in OrganizationSubscription.objects.filter(cohorts=cohort, status="active", start_date__lte=today(), end_date__gte=today()):
        qs = Learner.objects.filter(cohort__in=sub.cohorts.all())
        if learner is not None and learner.pk:
            qs = qs.exclude(pk=learner.pk)
        if sub.seats and qs.count() >= sub.seats:
            raise ValidationError({"cohort": f"Toutes les places de l'abonnement « {sub.plan.name} » sont utilisées ({sub.seats}). "
                                             "Augmentez le nombre de places pour ajouter des bénéficiaires."})


# --------------------------------------------------------------------------- accès au mois (facturation échelonnée §C)
def add_months(d, n):
    """Ajoute n mois à une date, jour borné à la fin du mois cible (ex. 31/01 + 1 mois -> 28/02)."""
    import calendar
    month_index = d.month - 1 + int(n)
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return d.replace(year=year, month=month, day=day)


def _subscription_duration_months(subscription):
    """Durée (en mois pleins, minimum 1) de la période d'abonnement d'entreprise couvrant la cohorte."""
    months = ((subscription.end_date.year - subscription.start_date.year) * 12
              + (subscription.end_date.month - subscription.start_date.month))
    return max(months, 1)


def months_covered_by_payment(invoice, subscription):
    """Nombre de mois pleins couverts par le cumul payé sur la facture PERSONNELLE de l'apprenant, au prorata de
    la durée de l'abonnement d'entreprise qui couvre sa cohorte (mensualité = total / durée).

    Une facture intégralement payée couvre TOUTE la période de l'abonnement, même si l'arrondi mensuel laisserait
    croire le contraire (ex. 85 000 FCFA payés en une fois pour 3 mensualités de 28 334 : 85000 // 28334 = 2 mois
    seulement en arithmétique entière, ce qui pénaliserait à tort un paiement intégral en une fois).
    """
    duration = _subscription_duration_months(subscription)
    if invoice.paid >= invoice.total:
        return duration
    monthly = Decimal(invoice.total) / duration
    if monthly <= 0:
        return duration    # facture à 0 : rien à répartir, on ne bloque pas sur une division par zéro
    return int(Decimal(invoice.paid) // monthly)


def access_valid_until(subscription, months_covered):
    """Dernier jour d'accès couvert par le cumul payé, à partir du début de l'abonnement d'entreprise."""
    return add_months(subscription.start_date, months_covered)


# --------------------------------------------------------------------------- droits d'accès
def learner_has_access(learner, feature="quizzes"):
    if not learner.school.subscription_required:
        return True
    flag = FEATURES[feature]
    t = today()
    for sub in LearnerSubscription.objects.filter(learner=learner, status="active", start_date__lte=t, end_date__gte=t).select_related("plan"):
        if getattr(sub.plan, flag) and sub.plan.category in ("", learner.category):
            return True
    if learner.cohort_id:
        from apps.billing.models import Invoice
        for sub in OrganizationSubscription.objects.filter(cohorts=learner.cohort_id, status="active", start_date__lte=t,
                                                           end_date__gte=t).select_related("plan"):
            if not (getattr(sub.plan, flag) and sub.plan.category in ("", learner.category)):
                continue
            # Palier additionnel (§C) : si une facture individuelle existe pour cette cohorte, l'accès est en plus
            # conditionné au cumul payé dessus (mensualité). Sans facture individuelle (ex. tarif négocié pris en
            # charge intégralement par l'organisation), on n'ajoute AUCUNE contrainte : comportement inchangé.
            invoice = (Invoice.objects.filter(learner=learner, cohort_id=learner.cohort_id, kind="invoice")
                      .order_by("-issue_date", "-pk").first())
            if invoice is None:
                return True
            if invoice.paid >= invoice.total:
                return True
            months = months_covered_by_payment(invoice, sub)
            if t <= access_valid_until(sub, months):
                return True
    return False


def learner_subscribed_to_offer(learner, offer):
    """Le candidat détient-il un abonnement ACTIF (en cours de validité) sur un plan lié à ce type de demande
    (Plan.linked_offer) — pour l'écran « mes demandes » : « Souscrire » vs « Déjà souscrit ». Même schéma de
    filtrage (statut + fenêtre de dates) que learner_has_access, mais le critère de correspondance est
    `plan.linked_offer == offer` plutôt qu'un flag de fonctionnalité."""
    t = today()
    if LearnerSubscription.objects.filter(learner=learner, plan__linked_offer=offer, status="active",
                                          start_date__lte=t, end_date__gte=t).exists():
        return True
    if learner.cohort_id and OrganizationSubscription.objects.filter(
            cohorts=learner.cohort_id, plan__linked_offer=offer, status="active",
            start_date__lte=t, end_date__gte=t).exists():
        return True
    return False


def require_access(learner, feature):
    if learner_has_access(learner, feature):
        return
    t = today()
    if learner.cohort_id:
        if OrganizationSubscription.objects.filter(cohorts=learner.cohort_id, status="suspended", end_date__gte=t).exists():
            raise PermissionDenied("L'abonnement de votre entreprise est suspendu (défaut de paiement). Contactez votre responsable.",
                                   code="subscription_suspended")
        # Abonnement d'entreprise actif mais mensualité personnelle en retard (§C) : message distinct, plus parlant
        # que le générique "abonnement requis" (approximation : on ne revérifie pas ici le flag/catégorie du plan,
        # seulement qu'un abonnement actif couvre la cohorte — learner_has_access reste la seule source de vérité
        # pour l'autorisation elle-même).
        from apps.billing.models import Invoice
        sub = (OrganizationSubscription.objects.filter(cohorts=learner.cohort_id, status="active", start_date__lte=t, end_date__gte=t)
               .select_related("plan").first())
        if sub is not None:
            invoice = (Invoice.objects.filter(learner=learner, cohort_id=learner.cohort_id, kind="invoice")
                      .order_by("-issue_date", "-pk").first())
            if invoice is not None and invoice.paid < invoice.total:
                raise PermissionDenied("Votre paiement mensuel n'est pas à jour. Réglez votre mensualité pour continuer.",
                                       code="installment_due")
    raise PermissionDenied("Abonnement requis : souscrivez à un plan (menu « Mon abonnement ») pour accéder à ce contenu.",
                           code="subscription_required")


# --------------------------------------------------------------------------- commande
def _resolve_target(user, plan, data):
    """Détermine le bénéficiaire (particulier / organisation / auto-école) selon le rôle de l'acheteur."""
    from apps.learners.models import Learner
    from apps.organizations.models import Organization
    role = user.role
    staff = role in SCHOOL_ROLES or role == AKWABA_ADMIN
    learner = org = school = None
    if plan.audience == "individual":
        if role == LEARNER:
            learner = Learner.objects.filter(user=user).first()
        elif staff:
            learner = Learner.objects.filter(pk=data.get("learner")).first()
        else:
            raise PermissionDenied("Souscription non autorisée pour votre rôle.")
        if not learner:
            raise ValidationError({"learner": "Apprenant introuvable."})
        school = learner.school
    elif plan.audience == "organization":
        if role == ORG_ADMIN:
            org = user.organization
        elif staff:
            org = Organization.objects.filter(pk=data.get("organization")).first()
        else:
            raise PermissionDenied("Souscription non autorisée pour votre rôle.")
        if not org:
            raise ValidationError({"organization": "Organisation introuvable."})
        school = org.school
    else:
        if role == AKWABA_ADMIN:
            school = School.objects.filter(pk=data.get("school")).first()
        elif role == DIRECTOR:
            school = user.school
        else:
            raise PermissionDenied("Seul le directeur peut souscrire l'abonnement de l'auto-école.")
        if not school:
            raise ValidationError({"school": "Auto-école introuvable."})
    if role != AKWABA_ADMIN and school != user.school:
        raise PermissionDenied("Hors de votre auto-école.")
    return school, learner, org


def build_order(user, plan, data):
    """Valide la demande et prépare (sans l'enregistrer) les paramètres de la commande."""
    if not plan.is_on_sale:
        raise ValidationError({"plan": "Ce plan n'est pas en vente actuellement (inactif ou hors de sa période de vente)."})
    school, learner, org = _resolve_target(user, plan, data)
    if plan.organization_id and (org is None or plan.organization_id != org.id):
        raise ValidationError({"plan": "Ce plan est réservé à une autre entreprise."})
    if plan.audience != "school" and plan.school_id not in (None, school.id):
        raise ValidationError({"plan": "Ce plan n'est pas proposé par votre auto-école."})
    if plan.audience == "school" and plan.school_id is not None:
        raise ValidationError({"plan": "Plan invalide."})
    if learner and plan.category and plan.category != learner.category:
        raise ValidationError({"plan": f"Ce plan est réservé au permis de conduire {plan.category}."})

    # §B — décision produit : un plan « attaché » à une offre (Plan.linked_offer, les 4 formules individuelles
    # vendables séparément depuis « mes demandes ») ne peut être souscrit qu'une fois qu'une demande de devis
    # VALIDÉE existe pour CETTE offre précise (statut approved/quoted/accepted) — « le candidat doit d'abord
    # faire valider sa demande, les ressources s'ouvrent, puis il paie son abonnement pour en bénéficier ».
    # Uniforme quelle que soit l'origine du compte (création auto à l'approbation d'un devis vitrine, import
    # d'organisation, inscription en ligne classique) et quel que soit l'auteur de l'achat (le candidat lui-même
    # ou le staff en son nom, cf. _resolve_target ci-dessus : `learner` est déjà résolu dans les deux cas) :
    # seule compte l'existence d'un devis validé pour ce couple (apprenant, offre).
    if learner is not None and plan.audience == "individual" and plan.linked_offer:
        from apps.admissions.models import IndividualQuote
        has_validated_quote = IndividualQuote.objects.filter(
            learner=learner, offer=plan.linked_offer, status__in=("approved", "quoted", "accepted")).exists()
        if not has_validated_quote:
            raise ValidationError({"plan": "Vous devez d'abord faire une demande pour cette formule et attendre sa "
                                           "validation par le secrétariat avant de pouvoir vous abonner."})

    # Un seul abonnement actif à la fois (particulier) : il faut attendre la fin de l'abonnement en
    # cours (qu'il vienne d'un achat individuel ou d'une cohorte d'organisation) avant d'en souscrire
    # un autre, quel que soit le plan visé.
    if learner is not None:
        current = current_learner_coverage(learner)
        if current is not None:
            raise ValidationError({"plan": f"Vous avez déjà un abonnement en cours jusqu'au {current.end_date:%d/%m/%Y}. "
                                           "Patientez jusqu'à son expiration pour souscrire un autre abonnement."})

    cohort_ids, extra, seats = [], 0, 0
    if plan.audience == "organization":
        # Même règle côté organisation : pas de double abonnement actif sur une cohorte déjà couverte.
        ids_preview = [int(i) for i in as_list(data, "cohorts")] or ([plan.cohort_id] if plan.cohort_id else [])
        if ids_preview:
            t = today()
            clash = OrganizationSubscription.objects.filter(cohorts__in=ids_preview, status="active",
                                                             start_date__lte=t, end_date__gte=t).select_related("plan").first()
            if clash is not None:
                raise ValidationError({"cohorts": f"Une cohorte sélectionnée a déjà un abonnement actif (« {clash.plan.name} », "
                                                  f"jusqu'au {clash.end_date:%d/%m/%Y}) : attendez son expiration."})
        from apps.learners.models import Learner
        from apps.organizations.models import Cohort
        ids = [int(i) for i in as_list(data, "cohorts")]
        if plan.cohort_id:                                   # plan réservé à une cohorte : couverture imposée
            ids = [plan.cohort_id]
        if not ids:
            raise ValidationError({"cohorts": "Sélectionnez au moins une cohorte à couvrir (créez-en une d'abord si besoin)."})
        cohorts = list(Cohort.objects.filter(pk__in=ids, organization=org, school=school))
        if len(cohorts) != len(set(ids)):
            raise ValidationError({"cohorts": "Cohorte inconnue ou n'appartenant pas à votre organisation."})
        if plan.max_cohorts and len(cohorts) > plan.max_cohorts:
            raise ValidationError({"cohorts": f"Ce plan couvre au maximum {plan.max_cohorts} cohorte(s)."})
        extra = int(data.get("extra_seats") or 0)
        if extra < 0 or (extra and not plan.extra_beneficiary_price):
            raise ValidationError({"extra_seats": "Places supplémentaires non proposées par ce plan."})
        seats = plan.included_beneficiaries + extra
        needed = Learner.objects.filter(cohort__in=cohorts).count()
        if plan.included_beneficiaries and needed > seats:
            raise ValidationError({"extra_seats": f"Les cohortes choisies comptent {needed} bénéficiaires pour {seats} place(s) : "
                                                  f"ajoutez au moins {needed - seats} place(s) supplémentaire(s)."})
        cohort_ids = [c.id for c in cohorts]

    # Achat à la carte (recyclage uniquement) : modules/séances choisis plutôt que le pack complet au prix plat.
    recycling_item_ids = [int(i) for i in as_list(data, "recycling_items")]
    recycling_items = recycling_items_for(plan, recycling_item_ids, school.id if school else None)
    # Nouveau permis / extension : on paie le devis (tarif par catégorie ou négocié), déduction faite de ce qui a
    # déjà été réglé au secrétariat — pas le tarif unique du plan.
    quote = quote_for_plan(learner, plan)
    amount = quote.balance if quote is not None else price_for(plan, extra, [i.pk for i in recycling_items])
    # Code promotionnel (paramétré dans l'administration) : réduction calculée et contrôlée ici, jamais par le navigateur
    promo, discount = None, Decimal(0)
    code = str(data.get("promo_code") or "").strip()
    if code:
        from . import promo as promo_rules
        promo, discount = promo_rules.apply(code, plan, school, learner, org, amount)
        amount = Decimal(amount) - discount
    return dict(school=school, learner=learner, organization=org, cohort_ids=cohort_ids, extra_seats=extra, seats=seats,
                amount=amount, currency=plan.currency, recycling_items=recycling_items, individual_quote=quote,
                promo_code=promo, discount_amount=discount)


@transaction.atomic
def create_order(user, plan, data):
    from apps.billing.models import Invoice, InvoiceLine
    params = build_order(user, plan, data)
    recycling_items = params.pop("recycling_items")
    order = SubscriptionOrder.objects.create(plan=plan, audience=plan.audience, created_by=user, method=data.get("method") or "cinetpay",
                                             payer_phone=data.get("phone") or "", **params)
    if recycling_items:
        order.recycling_items.set(recycling_items)
    if plan.audience != "school" and order.amount > 0:
        invoice = Invoice.objects.create(school=order.school, learner=order.learner, organization=order.organization,
                                         title=f"Abonnement {plan.name}", total=order.amount, issue_date=today())
        extra_unit = plan.extra_beneficiary_price
        if recycling_items:
            base, ratio = recycling_selection_price(plan, recycling_items)
            extra_unit = (Decimal(plan.extra_beneficiary_price) * ratio).quantize(Decimal(1))
            if base == sum((Decimal(i.price) for i in recycling_items), Decimal(0)):
                # prix = somme des éléments : une ligne par module / forfait choisi
                for item in recycling_items:
                    InvoiceLine.objects.create(invoice=invoice, description=item.label, quantity=1, unit_price=item.price)
            else:
                # pack complet remisé ou prix d'organisation au prorata : une ligne qui détaille le contenu
                labels = ", ".join(i.label for i in recycling_items)
                InvoiceLine.objects.create(invoice=invoice, quantity=1, unit_price=base,
                                           description=f"{plan.name} — {labels}"[:255])
        elif order.individual_quote_id:
            q = order.individual_quote
            cats = ", ".join(q.categories_requested if q.offer == "new_license" else q.categories_to_add) or "—"
            InvoiceLine.objects.create(invoice=invoice, quantity=1, unit_price=order.amount + order.discount_amount,
                                       description=f"{plan.name} — catégorie(s) {cats} (devis n° {q.pk})")
        else:
            InvoiceLine.objects.create(invoice=invoice, description=f"Abonnement {plan.name} ({plan.get_billing_cycle_display()})",
                                       quantity=1, unit_price=plan.price)
        if order.extra_seats:
            InvoiceLine.objects.create(invoice=invoice, description="Places supplémentaires", quantity=order.extra_seats,
                                       unit_price=extra_unit)
        if order.discount_amount:
            # les lignes gardent le prix normal ; la réduction du code promo figure sur la facture (et son PDF)
            invoice.discount_amount = order.discount_amount
            invoice.discount_reason = f"Code promo {order.promo_code.code} ({order.promo_code.label})"[:255]
            invoice.save(update_fields=["discount_amount", "discount_reason"])
        order.invoice = invoice
        order.save(update_fields=["invoice"])
    return order


def start_payment(order, user, base_url=None, return_qs=None):
    """Lance le paiement : CinetPay (redirection) ou encaissement manuel par le personnel. -> redirect_url ou None."""
    from apps.billing.models import Payment
    from apps.billing.services import confirm_payment
    if order.amount <= 0:
        return activate(order) and None
    if order.method in ("cash", "transfer", "other"):
        if user.role in (LEARNER, ORG_ADMIN):
            raise PermissionDenied("Ce mode de paiement est réservé au personnel de l'auto-école.")
        if not order.proof:
            raise ValidationError({"proof": "Preuve de paiement obligatoire (reçu signé, bordereau de versement ou virement)."})
        if order.invoice:
            p = Payment.objects.create(school=order.school, invoice=order.invoice, method=order.method, amount=order.amount,
                                       recorded_by=user, reference=order.proof_reference)
            confirm_payment(p)
        else:
            activate(order)
        return None
    try:
        result = providers.init_payment(order, order.created_by or user, order.payer_phone or getattr(user, "phone", ""),
                                        f"Abonnement {order.plan.name} #{order.pk}", base_url, return_qs=return_qs)
    except providers.PaymentError as e:
        invoice = order.invoice
        order.delete()          # rien n'a été encaissé : on ne garde ni commande ni facture orphelines
        if invoice:
            invoice.delete()
        raise ValidationError({"detail": str(e)})
    order.provider_ref = result.reference
    order.method = "cinetpay"
    order.save(update_fields=["provider_ref", "method", "updated_at"])
    if order.invoice:
        Payment.objects.create(school=order.school, invoice=order.invoice, method="cinetpay", amount=order.amount,
                               payer_phone=order.payer_phone, provider_ref=result.reference, recorded_by=user)
    return result.redirect_url


# --------------------------------------------------------------------------- confirmation
def _payment_of(order):
    return order.invoice.payments.filter(provider_ref=order.provider_ref).first() if order.invoice_id else None


def mark_paid(order, raw=None):
    from apps.billing.services import confirm_payment
    order.refresh_from_db()
    if order.status == "paid":
        return order
    payment = _payment_of(order)
    if payment:
        confirm_payment(payment, raw)      # -> on_invoice_paid -> activate()
    else:
        order.raw_payload = raw
        order.save(update_fields=["raw_payload"])
        activate(order)
    order.refresh_from_db()
    return order


def mark_failed(order, raw=None):
    from apps.billing.services import fail_payment
    order.refresh_from_db()
    if order.status != "pending":
        return order
    payment = _payment_of(order)
    if payment:
        fail_payment(payment, raw)
    order.status = "failed"
    order.raw_payload = raw
    order.save(update_fields=["status", "raw_payload", "updated_at"])
    if order.created_by:
        notify(order.created_by, "subscription_failed", "Paiement d'abonnement échoué", f"Le paiement de « {order.plan.name} » n'a pas abouti.")
    return order


def finalize(order):
    """Re-vérifie l'état du paiement auprès de CinetPay (jamais sur la foi du navigateur ou du webhook)."""
    order.refresh_from_db()
    if order.status != "pending" or not order.provider_ref:
        return order
    state, raw = providers.verify_payment(order.provider_ref)
    if state == "succeeded":
        return mark_paid(order, raw)
    if state == "failed":
        return mark_failed(order, raw)
    return order


def mock_confirm(order, success=True):
    if not providers.is_mock():
        raise providers.PaymentError("Simulation indisponible (mode sandbox réel actif).")
    return mark_paid(order, {"mock": True}) if success else mark_failed(order, {"mock": True})


def on_invoice_paid(invoice):
    """Appelé par billing.confirm_payment : active l'abonnement lié à la facture."""
    order = SubscriptionOrder.objects.filter(invoice=invoice, status="pending").first()
    if order and invoice.status == "paid":
        activate(order)


# --------------------------------------------------------------------------- activation
@transaction.atomic
def activate(order):
    plan, t = order.plan, today()
    order = SubscriptionOrder.objects.select_for_update().get(pk=order.pk)
    if order.status == "paid":
        return order
    if order.audience == "individual":
        qs = LearnerSubscription.objects.filter(learner=order.learner, status="active", end_date__gte=t)
    elif order.audience == "organization":
        qs = OrganizationSubscription.objects.filter(organization=order.organization, plan=plan, status="active", end_date__gte=t)
    else:
        qs = Subscription.objects.filter(school=order.school, status="active", end_date__gte=t)
    latest = qs.aggregate(m=Max("end_date"))["m"]
    start = max(t, latest + timedelta(days=1)) if latest else t      # un renouvellement s'ajoute à la suite
    end = start + timedelta(days=plan.duration_days)
    if order.audience == "individual":
        sub = LearnerSubscription.objects.create(school=order.school, learner=order.learner, plan=plan, order=order, start_date=start,
                                                 end_date=end, amount_paid=order.amount)
        who = order.learner.user
    elif order.audience == "organization":
        sub = OrganizationSubscription.objects.create(school=order.school, organization=order.organization, plan=plan, order=order,
                                                      start_date=start, end_date=end, amount_paid=order.amount, seats=order.seats)
        sub.cohorts.set(order.cohort_ids)
        who = None
    else:
        sub = Subscription.objects.create(school=order.school, plan=plan, start_date=start, end_date=end, status="active",
                                          amount_paid=order.amount)
        who = None
    order.status, order.paid_at, order.result_id = "paid", timezone.now(), sub.pk
    order.save(update_fields=["status", "paid_at", "result_id", "updated_at"])
    if order.audience == "individual" and order.learner_id and plan.linked_offer:
        accept_quote_for_order(order)
    msg = f"Votre abonnement « {plan.name} » est actif jusqu'au {end:%d/%m/%Y}."
    for u in {x for x in (order.created_by, who) if x}:
        notify(u, "subscription_active", "Abonnement activé", msg, channels=("inapp", "email"))
    return order


# --------------------------------------------------------------------------- vie des abonnements
def expire_subscriptions():
    t = today()
    n = 0
    for model in (LearnerSubscription, OrganizationSubscription, Subscription):
        n += model.objects.filter(status="active", end_date__lt=t).update(status="expired")
    return n


def send_subscription_reminders(days=(7, 3, 1)):
    """Rappels avant expiration (à planifier chaque jour, avec send_reminders)."""
    from apps.accounts.models import User
    from apps.core import push
    t, sent = today(), 0
    base = settings.PUBLIC_WEB_URL.rstrip("/")
    with push.batch():
        sent = _subscription_reminders(days, t, base, User)
    return sent


def _subscription_reminders(days, t, base, User):
    sent = 0
    for d in days:
        target = t + timedelta(days=d)
        for sub in LearnerSubscription.objects.filter(status="active", end_date=target).select_related("learner__user", "plan"):
            if sub.learner.user:
                text = f"« {sub.plan.name} » expire dans {d} jour(s)."
                # lien de renouvellement : e-mail / SMS seulement (jamais dans l'application ni dans la push)
                notify(sub.learner.user, "subscription_expiring", "Votre abonnement expire bientôt",
                       f"{text} Pensez à le renouveler pour garder l'accès.", channels=None,
                       external_message=f"{text} Renouvelez-le en ligne (Mobile Money ou carte) : {base}/my-subscription")
                sent += 1
        for sub in OrganizationSubscription.objects.filter(status="active", end_date=target).select_related("organization", "plan"):
            for u in User.objects.filter(organization=sub.organization, role=ORG_ADMIN, is_active=True):
                notify(u, "subscription_expiring", "Abonnement de l'organisation bientôt expiré",
                       f"« {sub.plan.name} » expire dans {d} jour(s).", channels=None,
                       external_message=f"« {sub.plan.name} » expire dans {d} jour(s). Renouvellement : {base}/subscriptions")
                sent += 1
    return sent


def set_cohorts(sub, cohort_ids):
    """Change les cohortes couvertes d'un abonnement d'organisation (respect du plafond du plan et des places)."""
    from apps.learners.models import Learner
    from apps.organizations.models import Cohort
    cohorts = list(Cohort.objects.filter(pk__in=cohort_ids, organization=sub.organization))
    if len(cohorts) != len(set(cohort_ids)) or not cohorts:
        raise ValidationError({"cohorts": "Sélection invalide."})
    if sub.plan.max_cohorts and len(cohorts) > sub.plan.max_cohorts:
        raise ValidationError({"cohorts": f"Ce plan couvre au maximum {sub.plan.max_cohorts} cohorte(s)."})
    needed = Learner.objects.filter(cohort__in=cohorts).count()
    if sub.seats and needed > sub.seats:
        raise ValidationError({"cohorts": f"Ces cohortes comptent {needed} bénéficiaires pour {sub.seats} place(s) souscrite(s)."})
    sub.cohorts.set(cohorts)
    return sub


# --------------------------------------------------------------------------- vue « mon abonnement »
def accept_quote_for_order(order):
    """À l'activation d'un abonnement lié à une offre : la demande validée correspondante passe à « Acceptée »
    (elle n'est plus « en cours », ce qui débloque une nouvelle demande de devis) et, pour un devis réglé en ligne,
    le paiement y est reporté pour que le secrétariat voie le même « payé / reste » que l'apprenant."""
    from apps.admissions.models import IndividualQuote
    qs = IndividualQuote.objects.select_for_update()
    if order.individual_quote_id:
        q = qs.filter(pk=order.individual_quote_id).first()
    else:
        q = qs.filter(learner_id=order.learner_id, offer=order.plan.linked_offer,
                      status__in=("approved", "quoted")).order_by("-created_at").first()
    if q is None:
        return
    fields = []
    if order.individual_quote_id and order.amount > 0:
        q.paid_amount = min(q.price, q.paid_amount + order.amount)
        fields.append("paid_amount")
    if q.status in ("approved", "quoted"):
        q.status = "accepted"
        fields.append("status")
    if fields:
        q.save(update_fields=fields + ["updated_at"])


def serialize_sub(sub):
    base = {"id": sub.id, "plan": sub.plan_id, "plan_name": sub.plan.name, "start_date": sub.start_date, "end_date": sub.end_date,
            "status": sub.status, "is_current": sub.is_current, "days_left": sub.days_left, "amount_paid": sub.amount_paid}
    if isinstance(sub, OrganizationSubscription):
        base.update(seats=sub.seats, seats_used=seats_used(sub), max_cohorts=sub.plan.max_cohorts,
                    cohorts=[{"id": c.id, "name": c.name, "learners": c.learners.count()} for c in sub.cohorts.all()])
    return base


# --------------------------------------------------------------------------- suspension (défaut de paiement)
def suspend(sub, reason="", actor=None):
    if sub.status != "active":
        raise ValidationError({"detail": "Seul un abonnement actif peut être suspendu."})
    sub.status, sub.suspended_at, sub.suspension_reason = "suspended", timezone.now(), (reason or "Défaut de paiement")[:255]
    sub.save(update_fields=["status", "suspended_at", "suspension_reason", "updated_at"])
    _notify_suspension(sub, True)
    return sub


def reactivate(sub, actor=None):
    if sub.status != "suspended":
        raise ValidationError({"detail": "Cet abonnement n'est pas suspendu."})
    if sub.end_date < today():
        sub.status = "expired"
    else:
        sub.status = "active"
    sub.suspended_at, sub.suspension_reason = None, ""
    sub.save(update_fields=["status", "suspended_at", "suspension_reason", "updated_at"])
    _notify_suspension(sub, False)
    return sub


def suspend_organization(org, reason=""):
    """Suspend TOUS les abonnements actifs d'une entreprise (les bénéficiaires de ses cohortes perdent l'accès)."""
    return [suspend(s, reason) for s in OrganizationSubscription.objects.filter(organization=org, status="active")]


def reactivate_organization(org):
    return [reactivate(s) for s in OrganizationSubscription.objects.filter(organization=org, status="suspended")]


def _notify_suspension(sub, suspended):
    from apps.accounts.models import User
    if isinstance(sub, OrganizationSubscription):
        targets = User.objects.filter(organization=sub.organization, role=ORG_ADMIN, is_active=True)
        who = sub.organization.name
    else:
        targets = [sub.learner.user] if sub.learner.user else []
        who = "votre compte"
    title = "Abonnement suspendu" if suspended else "Abonnement réactivé"
    msg = (f"L'abonnement « {sub.plan.name} » de {who} est suspendu : {sub.suspension_reason}. Régularisez le paiement pour rétablir l'accès."
           if suspended else f"L'abonnement « {sub.plan.name} » de {who} est de nouveau actif.")
    for u in targets:
        notify(u, "subscription_suspended" if suspended else "subscription_reactivated", title, msg, channels=("inapp", "email"))


def next_period(plan, latest_end):
    """Période de validité qu'obtiendrait un achat maintenant (un renouvellement s'ajoute à la suite)."""
    t = today()
    start = max(t, latest_end + timedelta(days=1)) if latest_end else t
    return start, start + timedelta(days=plan.duration_days)
