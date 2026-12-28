import re

from django.conf import settings
from django.db.models import Max, Q
from django.http import FileResponse, Http404
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.core import audit
from apps.core.permissions import AKWABA_ADMIN, DIRECTOR, INSTRUCTOR, LEARNER, ORG_ADMIN, ORG_ROLES, SCHOOL_ROLES
from apps.core.viewsets import BaseModelSerializer, ScopedModelViewSet
from apps.learners.models import Learner
from apps.schools.models import Plan, Subscription
from apps.schools.views import PlanSerializer

from . import paylink, providers, services
from .models import LearnerSubscription, OrganizationSubscription, PromoCode, SubscriptionOrder


def frontend_base(request):
    """Origine réelle de l'application web (pour les URL de retour de paiement).

    Le front envoie son origine : sinon l'utilisateur, redirigé vers une autre origine (autre port), y perdrait sa session.
    Une origine n'est acceptée que si elle est autorisée (PUBLIC_WEB_URL, CORS, ou localhost en DEBUG).
    """
    o = (request.data.get("origin") or request.headers.get("Origin") or "").rstrip("/")
    ok = o and (o == settings.PUBLIC_WEB_URL.rstrip("/") or o in getattr(settings, "CORS_ALLOWED_ORIGINS", [])
                or (settings.DEBUG and re.match(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$", o)))
    return o if ok else settings.PUBLIC_WEB_URL


MANUAL = ("cash", "transfer", "other")


def _check_proof(f):
    if f is None:
        return
    if f.size > 5 * 1024 * 1024:
        raise serializers.ValidationError({"proof": "Fichier trop lourd (5 Mo max)."})
    if not ((f.content_type or "").startswith("image/") or f.content_type == "application/pdf"):
        raise serializers.ValidationError({"proof": "Image ou PDF uniquement."})


class OrderSerializer(serializers.ModelSerializer):
    has_proof = serializers.SerializerMethodField()
    plan_name = serializers.CharField(source="plan.name", read_only=True)
    learner_name = serializers.CharField(source="learner.full_name", read_only=True, default=None)
    organization_name = serializers.CharField(source="organization.name", read_only=True, default=None)
    school_name = serializers.CharField(source="school.__str__", read_only=True)
    invoice_number = serializers.CharField(source="invoice.number", read_only=True, default=None)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    recycling_items = serializers.SerializerMethodField()
    promo_code_label = serializers.SerializerMethodField()

    def get_promo_code_label(self, o):
        return f"{o.promo_code.code} ({o.promo_code.label})" if o.promo_code_id else None

    class Meta:
        model = SubscriptionOrder
        exclude = ["raw_payload", "created_by", "proof"]

    def get_has_proof(self, o):
        return bool(o.proof)

    def get_recycling_items(self, o):
        """Détail (pas seulement les id) des modules/séances choisis pour un achat à la carte (recyclage) ;
        liste vide = achat du pack complet au prix plat du plan (comportement inchangé)."""
        return [{"id": i.id, "label": i.label, "price": i.price} for i in o.recycling_items.all()]


class OrderViewSet(ScopedModelViewSet):
    resource = "subscription_orders"
    queryset = SubscriptionOrder.objects.select_related("plan", "learner", "organization", "school", "invoice")
    serializer_class = OrderSerializer
    org_lookup = "organization"
    learner_lookup = "learner__user"
    http_method_names = ["get", "post", "head", "options"]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    action_verbs = {"verify": "view", "mock_confirm": "create", "cancel": "create", "grant": "administer", "proof": "view",
                    "preview": "create"}
    filterset_fields = ["status", "audience", "plan", "learner", "organization", "school"]
    search_fields = ["provider_ref", "plan__name", "learner__last_name", "organization__name"]

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.user.role not in (AKWABA_ADMIN, DIRECTOR):
            qs = qs.exclude(audience="school")
        return qs

    @action(detail=False, methods=["post"])
    def preview(self, request):
        """Prix avant paiement, code promo compris : {plan, promo_code, cohorts, extra_seats, recycling_items}.
        Mêmes contrôles que la commande, sans rien enregistrer."""
        plan = Plan.objects.filter(pk=request.data.get("plan")).first()
        if not plan:
            return Response({"plan": "Plan introuvable."}, status=400)
        p = services.build_order(request.user, plan, request.data)
        promo = p["promo_code"]
        return Response({"amount_before": p["amount"] + p["discount_amount"], "discount": p["discount_amount"],
                         "amount": p["amount"], "promo_code": promo.code if promo else None,
                         "promo_label": promo.label if promo else None,
                         "promo_description": promo.description if promo else ""})

    def create(self, request, *args, **kwargs):
        """Checkout : crée la commande puis lance le paiement CinetPay (ou l'encaissement manuel du personnel)."""
        d = request.data
        plan = Plan.objects.filter(pk=d.get("plan")).first()
        if not plan:
            return Response({"plan": "Plan introuvable."}, status=400)
        method = d.get("method") or "cinetpay"
        proof = request.FILES.get("proof")
        if method in MANUAL:
            if request.user.role in (LEARNER, ORG_ADMIN):
                raise PermissionDenied("Ce mode de paiement est réservé au personnel de l'auto-école.")
            if proof is None:
                return Response({"proof": "Preuve de paiement obligatoire pour un règlement en espèces / virement (reçu signé, bordereau)."}, status=400)
            _check_proof(proof)
        order = services.create_order(request.user, plan, d)
        if proof is not None and method in MANUAL:
            order.proof, order.proof_reference = proof, (d.get("proof_reference") or "")[:100]
            order.save(update_fields=["proof", "proof_reference"])
        try:
            url = services.start_payment(order, request.user, frontend_base(request))
        except PermissionDenied:
            invoice = order.invoice
            order.delete()
            if invoice:
                invoice.delete()
            raise
        audit.log(request, "subscription_order", order, new={"plan": plan.name, "amount": str(order.amount), "method": order.method})
        order.refresh_from_db()
        return Response({"order": OrderSerializer(order).data, "redirect_url": url, "mock": providers.is_mock() and bool(url)}, status=201)

    @action(detail=True, methods=["get"])
    def proof(self, request, pk=None):
        """Téléchargement protégé (authentifié, tracé) de la preuve de paiement."""
        order = self.get_object()
        if not order.proof:
            raise Http404
        audit.log(request, "download_payment_proof", order)
        return FileResponse(order.proof.open("rb"), as_attachment=False, filename=order.proof.name.split("/")[-1])

    @action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        """Retour de la page de paiement : re-vérification serveur du statut auprès de CinetPay."""
        order = self.get_object()
        try:
            order = services.finalize(order)
        except providers.PaymentError as e:
            return Response({"detail": str(e), "order": OrderSerializer(order).data}, status=502)
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["post"], url_path="mock-confirm")
    def mock_confirm(self, request, pk=None):
        order = self.get_object()
        try:
            order = services.mock_confirm(order, request.data.get("success", True) not in (False, "false", "0"))
        except providers.PaymentError as e:
            return Response({"detail": str(e)}, status=404)
        audit.log(request, "subscription_mock_confirm", order, new={"status": order.status})
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        order = self.get_object()
        if order.status != "pending":
            return Response({"detail": "Seules les commandes en attente peuvent être annulées."}, status=400)
        order.status = "cancelled"
        order.save(update_fields=["status", "updated_at"])
        audit.log(request, "subscription_cancel", order)
        return Response(OrderSerializer(order).data)

    @action(detail=False, methods=["post"])
    def grant(self, request):
        """Octroi gratuit d'un abonnement (geste commercial, partenariat) : commande à 0 FCFA, tracée dans l'audit."""
        plan = Plan.objects.filter(pk=request.data.get("plan")).first()
        if not plan:
            return Response({"plan": "Plan introuvable."}, status=400)
        order = services.create_order(request.user, plan, request.data)
        order.amount, order.method = 0, "grant"
        order.save(update_fields=["amount", "method"])
        if order.invoice:
            order.invoice.delete()
        services.activate(order)
        audit.log(request, "subscription_grant", order, new={"plan": plan.name})
        order.refresh_from_db()
        return Response(OrderSerializer(order).data, status=201)


class SuspensionMixin:
    """suspend / reactivate d'un abonnement (défaut de paiement). Réservé à ceux qui ont le droit « administer »."""

    @action(detail=True, methods=["post"])
    def suspend(self, request, pk=None):
        sub = services.suspend(self.get_object(), request.data.get("reason", ""), request.user)
        audit.log(request, "subscription_suspend", sub, new={"reason": sub.suspension_reason})
        return Response(self.get_serializer(sub).data)

    @action(detail=True, methods=["post"])
    def reactivate(self, request, pk=None):
        sub = services.reactivate(self.get_object(), request.user)
        audit.log(request, "subscription_reactivate", sub)
        return Response(self.get_serializer(sub).data)


class LearnerSubSerializer(serializers.ModelSerializer):
    plan_name = serializers.CharField(source="plan.name", read_only=True)
    learner_name = serializers.CharField(source="learner.full_name", read_only=True)
    is_current = serializers.BooleanField(read_only=True)
    days_left = serializers.IntegerField(read_only=True)

    class Meta:
        model = LearnerSubscription
        fields = "__all__"


class PromoCodeSerializer(BaseModelSerializer):
    uses = serializers.SerializerMethodField()
    label = serializers.CharField(read_only=True)
    plan_names = serializers.SerializerMethodField()

    class Meta:
        model = PromoCode
        fields = ["id", "school", "code", "description", "discount_type", "value", "plans", "plan_names", "audience",
                  "valid_from", "valid_until", "max_uses", "max_uses_per_customer", "is_active", "uses", "label",
                  "created_at"]
        read_only_fields = ["school"]
        validators = []          # unicité (auto-école, code) contrôlée dans validate() : l'auto-école n'est pas saisie

    def get_uses(self, o):
        return o.orders.filter(status="paid").count()

    def get_plan_names(self, o):
        return [p.name for p in o.plans.all()]

    def validate_code(self, v):
        v = (v or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{3,40}", v):
            raise serializers.ValidationError("3 à 40 caractères : lettres, chiffres, tiret ou tiret bas, sans espace.")
        return v

    def validate(self, attrs):
        user = self.context["request"].user
        school = self.instance.school if self.instance else (None if user.role == AKWABA_ADMIN else user.school)
        kind = attrs.get("discount_type", getattr(self.instance, "discount_type", PromoCode.PERCENT))
        value = attrs.get("value", getattr(self.instance, "value", None))
        if value is None or value <= 0:
            raise serializers.ValidationError({"value": "La réduction doit être positive."})
        if kind == PromoCode.PERCENT and value > 100:
            raise serializers.ValidationError({"value": "Un pourcentage ne peut pas dépasser 100."})
        start, end = attrs.get("valid_from", getattr(self.instance, "valid_from", None)), attrs.get("valid_until", getattr(self.instance, "valid_until", None))
        if start and end and end < start:
            raise serializers.ValidationError({"valid_until": "La date de fin précède la date de début."})
        code = attrs.get("code", getattr(self.instance, "code", ""))
        dup = PromoCode.objects.filter(code=code, school=school).exclude(pk=getattr(self.instance, "pk", None))
        if dup.exists():
            raise serializers.ValidationError({"code": "Ce code existe déjà."})
        for p in attrs.get("plans", []):
            if p.audience not in ("individual", "organization") or (school is not None and p.school_id not in (None, school.id)):
                raise serializers.ValidationError({"plans": f"Offre « {p.name} » non autorisée pour ce code."})
        return attrs


class PromoCodeViewSet(ScopedModelViewSet):
    """Codes promotionnels sur les offres, paramétrés depuis l'administration (directeur, administrateur Akwaba)."""
    resource = "promo_codes"
    queryset = PromoCode.objects.prefetch_related("plans")
    serializer_class = PromoCodeSerializer
    filterset_fields = ["is_active", "discount_type", "audience", "school"]
    search_fields = ["code", "description"]

    def before_create(self, serializer, kwargs):
        kwargs["created_by"] = self.request.user      # l'auto-école est imposée par ScopedModelViewSet (vide pour Akwaba)

    def perform_destroy(self, instance):
        if instance.orders.exists():
            raise serializers.ValidationError({"detail": "Ce code a déjà servi : désactivez-le plutôt que de le supprimer."})
        super().perform_destroy(instance)


class LearnerSubscriptionViewSet(SuspensionMixin, ScopedModelViewSet):
    resource = "member_subscriptions"
    queryset = LearnerSubscription.objects.select_related("plan", "learner")
    serializer_class = LearnerSubSerializer
    learner_lookup = "learner__user"
    http_method_names = ["get", "post", "head", "options"]
    action_verbs = {"cancel": "delete", "suspend": "administer", "reactivate": "administer"}
    filterset_fields = ["status", "plan", "learner"]
    search_fields = ["learner__last_name", "learner__first_name", "learner__matricule", "plan__name"]

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        sub = self.get_object()
        sub.status = "cancelled"
        sub.save(update_fields=["status", "updated_at"])
        audit.log(request, "subscription_cancel", sub)
        return Response(self.get_serializer(sub).data)


class OrgSubSerializer(serializers.ModelSerializer):
    plan_name = serializers.CharField(source="plan.name", read_only=True)
    organization_name = serializers.CharField(source="organization.name", read_only=True)
    is_current = serializers.BooleanField(read_only=True)
    days_left = serializers.IntegerField(read_only=True)
    seats_used = serializers.SerializerMethodField()
    cohort_details = serializers.SerializerMethodField()
    max_cohorts = serializers.IntegerField(source="plan.max_cohorts", read_only=True)

    class Meta:
        model = OrganizationSubscription
        fields = "__all__"

    def get_seats_used(self, sub):
        return services.seats_used(sub)

    def get_cohort_details(self, sub):
        return [{"id": c.id, "name": c.name, "learners": c.learners.count()} for c in sub.cohorts.all()]


class OrganizationSubscriptionViewSet(SuspensionMixin, ScopedModelViewSet):
    resource = "member_subscriptions"
    queryset = OrganizationSubscription.objects.select_related("plan", "organization").prefetch_related("cohorts")
    serializer_class = OrgSubSerializer
    org_lookup = "organization"
    http_method_names = ["get", "post", "head", "options"]
    action_verbs = {"cohorts": "change", "cancel": "delete", "suspend": "administer", "reactivate": "administer",
                    "suspend_all": "administer", "reactivate_all": "administer"}
    filterset_fields = ["status", "plan", "organization"]
    search_fields = ["organization__name", "plan__name"]

    def _org(self, request):
        from apps.organizations.models import Organization
        org = Organization.objects.filter(pk=request.data.get("organization")).first()
        if org is None or (request.user.role != AKWABA_ADMIN and org.school_id != request.user.school_id):
            raise serializers.ValidationError({"organization": "Entreprise introuvable."})
        return org

    @action(detail=False, methods=["post"], url_path="suspend-all")
    def suspend_all(self, request):
        """Suspend tous les plans actifs d'une entreprise (défaut de paiement)."""
        org = self._org(request)
        subs = services.suspend_organization(org, request.data.get("reason", ""))
        audit.log(request, "subscription_suspend_all", org, model="organizations.Organization", new={"count": len(subs)})
        return Response({"suspended": len(subs), "organization": org.name})

    @action(detail=False, methods=["post"], url_path="reactivate-all")
    def reactivate_all(self, request):
        org = self._org(request)
        subs = services.reactivate_organization(org)
        audit.log(request, "subscription_reactivate_all", org, model="organizations.Organization", new={"count": len(subs)})
        return Response({"reactivated": len(subs), "organization": org.name})

    @action(detail=True, methods=["post"])
    def cohorts(self, request, pk=None):
        """Change les cohortes couvertes (dans la limite du plan et des places souscrites)."""
        sub = self.get_object()
        services.set_cohorts(sub, [int(i) for i in services.as_list(request.data, "cohorts")])
        audit.log(request, "subscription_cohorts", sub, new={"cohorts": [c.id for c in sub.cohorts.all()]})
        return Response(self.get_serializer(sub).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        sub = self.get_object()
        sub.status = "cancelled"
        sub.save(update_fields=["status", "updated_at"])
        audit.log(request, "subscription_cancel", sub)
        return Response(self.get_serializer(sub).data)


class MySubscriptionView(APIView):
    """Écran « Mon abonnement » : situation courante + plans proposés + commandes récentes, selon le rôle."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        u = request.user
        services.expire_subscriptions()
        if u.role == LEARNER:
            audience = "individual"
        elif u.role in ORG_ROLES:
            audience = "organization"
        elif u.role in (DIRECTOR,) or u.role == AKWABA_ADMIN:
            audience = "school"
        else:
            return Response({"audience": None})
        school = u.school
        data = {"audience": audience, "can_buy": u.role in (LEARNER, ORG_ADMIN, DIRECTOR),
                "required": bool(school and school.subscription_required), "mock": providers.is_mock(),
                "current": None, "upcoming": [], "history": [], "cohorts": [], "learner": None}
        t = services.today()
        plans = Plan.objects.filter(audience=audience, is_active=True).filter(
            Q(available_from__isnull=True) | Q(available_from__lte=t)).filter(Q(available_until__isnull=True) | Q(available_until__gte=t))
        if audience == "school":
            plans = plans.filter(school__isnull=True)
        else:
            plans = plans.filter(Q(school=school) | Q(school__isnull=True))
        if audience == "organization":
            plans = plans.filter(Q(organization__isnull=True) | Q(organization=u.organization)).filter(
                Q(cohort__isnull=True) | Q(cohort__organization=u.organization))
        if audience == "individual":
            learner = Learner.objects.filter(user=u).first()
            if learner:
                plans = plans.filter(Q(category="") | Q(category=learner.category))
                subs = list(LearnerSubscription.objects.filter(learner=learner).select_related("plan"))
                data["learner"] = {"id": learner.id, "category": learner.category, "school": learner.school_id}
        elif audience == "organization":
            org = u.organization
            subs = list(OrganizationSubscription.objects.filter(organization=org).select_related("plan").prefetch_related("cohorts")) if org else []
            if org:
                from apps.organizations.models import Cohort
                covered = {c.id for s in subs if s.status == "active" and s.end_date >= t for c in s.cohorts.all()}
                data["cohorts"] = [{"id": c.id, "name": c.name, "learners": c.learners.count(), "covered": c.id in covered,
                                    "status": c.status} for c in Cohort.objects.filter(organization=org)]
        else:
            subs = list(Subscription.objects.filter(school=school).select_related("plan")) if school else []
        active = [s for s in subs if s.status == "active" and s.end_date >= t]
        active.sort(key=lambda s: s.start_date)
        ser = (lambda s: services.serialize_sub(s)) if audience != "school" else (lambda s: {
            "id": s.id, "plan": s.plan_id, "plan_name": s.plan.name, "start_date": s.start_date, "end_date": s.end_date, "status": s.status,
            "is_current": s.status == "active" and s.start_date <= t <= s.end_date, "days_left": max((s.end_date - t).days, 0),
            "amount_paid": s.amount_paid})
        cur = [s for s in active if s.start_date <= t]
        data["current"] = ser(cur[-1] if cur else active[0]) if active else None
        if data["current"] and not cur:
            data["current"]["is_current"] = False
        data["upcoming"] = [ser(s) for s in active if s.start_date > t]
        data["history"] = [ser(s) for s in sorted(subs, key=lambda s: s.end_date, reverse=True)[:10]]
        if audience == "school" and school:
            from apps.schools.services import usage
            data["usage"] = usage(school)
        data["suspended"] = [{"id": x["id"], "plan_name": x["plan_name"], "end_date": x["end_date"], "reason": x["reason"]} for x in [
            {"id": sub.id, "plan_name": sub.plan.name, "end_date": sub.end_date, "reason": sub.suspension_reason}
            for sub in subs if sub.status == "suspended" and sub.end_date >= t]]
        if audience == "individual" and data["learner"]:
            # bénéficiaire d'une cohorte dont l'abonnement d'entreprise est suspendu : message explicite
            lrn = Learner.objects.filter(user=u).first()
            if lrn and lrn.cohort_id:
                for sub in OrganizationSubscription.objects.filter(cohorts=lrn.cohort_id, status="suspended", end_date__gte=t).select_related("plan"):
                    data["suspended"].append({"id": f"org{sub.id}", "plan_name": f"{sub.plan.name} (abonnement de votre entreprise)",
                                              "end_date": sub.end_date, "reason": sub.suspension_reason})
        latest = max((x.end_date for x in active), default=None)
        plan_rows = PlanSerializer(plans.order_by("sort_order", "price"), many=True).data
        me = Learner.objects.filter(user=u).first() if audience == "individual" else None
        if me is not None:
            # Abonnement qui empêche toute nouvelle souscription (le sien ou celui de son organisation) : le web et le
            # mobile désactivent l'achat et affichent la date à partir de laquelle il redevient possible.
            cov = services.current_learner_coverage(me)
            data["blocking"] = None if cov is None else {
                "plan_name": cov.plan.name, "end_date": cov.end_date,
                "source": "organization" if isinstance(cov, OrganizationSubscription) else "individual",
                "organization_name": cov.organization.name if isinstance(cov, OrganizationSubscription) else None}
        for row, plan in zip(plan_rows, plans.order_by("sort_order", "price")):
            st, en = services.next_period(plan, latest)
            row["starts_on"], row["ends_on"] = st, en
            if me is not None:
                # Montant réellement facturé à cet apprenant (reste à payer de son devis nouveau permis / extension,
                # sinon prix du plan) : c'est ce que le web et le mobile affichent sur le bouton de souscription.
                quote = services.quote_for_plan(me, plan)
                row["price_for_you"] = quote.balance if quote is not None else plan.price
                row["quote_id"] = quote.pk if quote is not None else None
        data["plans"] = plan_rows
        orders = SubscriptionOrder.objects.filter(created_by=u)[:8] if u.role != AKWABA_ADMIN else SubscriptionOrder.objects.none()
        data["orders"] = OrderSerializer(orders, many=True).data
        return Response(data)


class CinetPayWebhookView(APIView):
    """notify_url CinetPay. Le corps n'est jamais cru : le statut est re-vérifié auprès de CinetPay."""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "webhook"

    def get(self, request):
        return Response(status=200)   # CinetPay teste l'accessibilité de la notify_url en GET

    def post(self, request):
        ref = request.data.get("merchant_transaction_id") or request.data.get("cpm_trans_id")
        if not ref:
            return Response(status=404)
        order = SubscriptionOrder.objects.filter(provider_ref=ref).first()
        if order:
            try:
                order = services.finalize(order)
            except providers.PaymentError:
                return Response(status=502)   # CinetPay renverra la notification
            audit.log(request, "cinetpay_webhook", order, new={"status": order.status}, model="subscriptions.SubscriptionOrder")
            return Response({"result": order.status})
        # Pas un SubscriptionOrder : peut-être un règlement direct de facture apprenant (§D, hors SubscriptionOrder).
        from apps.billing.models import Payment
        from apps.billing.services import finalize_payment
        payment = Payment.objects.filter(provider_ref=ref, method="cinetpay").first()
        if not payment:
            return Response(status=404)
        try:
            payment = finalize_payment(payment)
        except providers.PaymentError:
            return Response(status=502)
        audit.log(request, "cinetpay_webhook_invoice_payment", payment, new={"status": payment.status}, model="billing.Payment")
        return Response({"result": payment.status})


# --------------------------------------------------------------------------- lien de paiement d'un devis (sans connexion)
def _first_error(exc):
    d = getattr(exc, "detail", exc)
    while isinstance(d, (dict, list)):
        d = next(iter(d.values())) if isinstance(d, dict) else (d[0] if d else "")
    return str(d)


class PayLinkView(APIView):
    """Page publique /payer/<lien> : régler un devis particulier sans se connecter (lien signé, reçu par e-mail /
    WhatsApp). GET : résumé ; POST preview / checkout / verify / mock-confirm. Ne donne accès qu'à ce paiement."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "paylink"

    def _context(self, token):
        try:
            quote = paylink.resolve(token)
        except paylink.LinkError as e:
            return None, None, None, Response({"state": "invalid", "message": str(e)}, status=404)
        user = quote.learner.user if quote.learner_id and quote.learner and quote.learner.user_id else None
        plan = paylink.plan_for(quote)
        return quote, user, plan, None

    def _data(self, request):
        return {"promo_code": request.data.get("promo_code") or "", "recycling_items": request.data.get("recycling_items") or [],
                "phone": request.data.get("phone") or "", "method": "cinetpay"}

    def get(self, request, token, step=None):
        quote, user, plan, err = self._context(token)
        if err:
            return err
        school = quote.school
        cats = quote.categories_requested if quote.offer == "new_license" else quote.categories_to_add
        info = {
            "school": str(school), "school_phone": school.phone, "first_name": quote.first_name,
            "offer": quote.offer, "offer_label": quote.get_offer_display(), "categories": cats or [],
            "quote_number": quote.pk, "quote_price": quote.price, "already_paid": quote.paid_amount,
            "plan": None, "mock": providers.is_mock(), "recycling_items": [],
        }
        if plan:
            info["plan"] = {"name": plan.name, "description": plan.description, "features": plan.features or [],
                            "cycle": plan.get_billing_cycle_display(), "includes_courses": plan.includes_courses,
                            "includes_quizzes": plan.includes_quizzes, "includes_exams": plan.includes_exams}
            info["recycling_items"] = [{"id": i.id, "label": i.label, "price": i.price}
                                       for i in services.recycling_catalogue(plan, school.id)]
        if user is None or plan is None:
            info.update(state="unavailable", message="Le paiement en ligne n'est pas encore ouvert pour ce devis : "
                                                     "contactez le secrétariat de l'auto-école.")
            return Response(info)
        try:
            p = services.build_order(user, plan, {})
        except (serializers.ValidationError, PermissionDenied) as e:
            msg = _first_error(e)
            current = services.current_learner_coverage(quote.learner)
            paid = (current is not None and getattr(current.plan, "linked_offer", None) == quote.offer) or \
                SubscriptionOrder.objects.filter(individual_quote=quote, status="paid").exists()
            info.update(state="paid" if paid else "unavailable",
                        message="Ce devis est déjà réglé : votre accès est actif." if paid else msg)
            return Response(info)
        info.update(state="payable", amount=p["amount"])
        return Response(info)

    def post(self, request, token, step=None):
        quote, user, plan, err = self._context(token)
        if err:
            return err
        if user is None or plan is None:
            return Response({"detail": "Paiement en ligne indisponible pour ce devis."}, status=400)
        data = self._data(request)
        if step == "preview":
            p = services.build_order(user, plan, data)
            promo = p["promo_code"]
            return Response({"amount_before": p["amount"] + p["discount_amount"], "discount": p["discount_amount"],
                             "amount": p["amount"], "promo_code": promo.code if promo else None,
                             "promo_label": promo.label if promo else None,
                             "promo_description": promo.description if promo else ""})
        if step == "checkout":
            order = services.create_order(user, plan, data)
            url = services.start_payment(order, user, frontend_base(request), return_qs=f"order={order.pk}&pay={token}")
            order.refresh_from_db()
            audit.log(request, "paylink_checkout", order, user=user, new={"quote": quote.pk, "amount": str(order.amount)})
            return Response({"order": order.pk, "status": order.status, "redirect_url": url, "mock": providers.is_mock() and bool(url)},
                            status=201)
        order = SubscriptionOrder.objects.filter(pk=request.data.get("order"), learner=quote.learner).select_related("plan").first()
        if order is None:
            return Response({"detail": "Commande introuvable."}, status=404)
        if step == "mock-confirm":
            if not providers.is_mock():
                return Response({"detail": "Simulation indisponible."}, status=404)
            order = services.mock_confirm(order, request.data.get("success", True) not in (False, "false", "0"))
        elif step == "verify":
            try:
                order = services.finalize(order)
            except providers.PaymentError as e:
                return Response({"detail": str(e)}, status=502)
        else:
            return Response({"detail": "Action inconnue."}, status=404)
        return Response({"order": order.pk, "status": order.status, "amount": order.amount, "plan_name": order.plan.name,
                         "discount": order.discount_amount, "provider_ref": order.provider_ref})
