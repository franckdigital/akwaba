from django.db.models import Q
from django.http import FileResponse
from rest_framework import serializers
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.core import audit
from apps.core.notify import notify
from apps.core.permissions import AKWABA_ADMIN
from apps.core.viewsets import BaseModelSerializer, ScopedModelViewSet, make_serializer
from apps.subscriptions.services import learner_subscribed_to_offer

from . import services
from .models import (AVAILABLE_VARIABLES, STATUS, IndividualQuote, MessageTemplate, OfferCategoryPrice, OfferTypeConfig,
                     PermitBundle, PermitCandidate, QuoteRejectReason, RecyclingItem, RecyclingReminderSettings,
                     LICENSE_LETTERS, normalize_categories)

RecyclingItemSerializer = make_serializer(
    RecyclingItem, extra_fields={"duration_minutes": serializers.IntegerField(read_only=True)})


class RecyclingItemViewSet(ScopedModelViewSet):
    resource = "recycling_items"
    queryset = RecyclingItem.objects.prefetch_related("modules")
    serializer_class = RecyclingItemSerializer
    filterset_fields = ["kind", "is_active"]
    search_fields = ["label"]


class OfferTypeConfigSerializer(BaseModelSerializer):
    school_name = serializers.CharField(source="school.commercial_name", read_only=True, default="")
    offer_label = serializers.CharField(source="get_offer_display", read_only=True)

    class Meta:
        model = OfferTypeConfig
        fields = "__all__"


class OfferTypeConfigViewSet(ScopedModelViewSet):
    """Paramétrage, côté secrétariat/direction, du contenu « ce qui est inclus » par type de demande.

    Chaque sauvegarde (création/modification) resynchronise automatiquement le Plan individuel « attaché »
    à cette offre (cf. services.sync_plan_for_offer_config) : le staff n'a pas à relancer la commande
    sync_offer_type_plans après avoir changé un prix/des features depuis l'admin."""
    resource = "offer_type_configs"
    queryset = OfferTypeConfig.objects.select_related("school").prefetch_related("courses", "recycling_items")
    serializer_class = OfferTypeConfigSerializer
    filterset_fields = ["offer", "is_active"]
    search_fields = ["title"]

    def after_create(self, instance):
        services.sync_plan_for_offer_config(instance)

    def perform_update(self, serializer):
        super().perform_update(serializer)
        services.sync_plan_for_offer_config(serializer.instance)


class MessageTemplateSerializer(BaseModelSerializer):
    school_name = serializers.CharField(source="school.commercial_name", read_only=True, default="")
    key_label = serializers.CharField(source="get_key_display", read_only=True)
    available_variables = serializers.SerializerMethodField()

    class Meta:
        model = MessageTemplate
        fields = "__all__"

    def get_available_variables(self, obj):
        return AVAILABLE_VARIABLES.get(obj.key, [])


class MessageTemplateViewSet(ScopedModelViewSet):
    """CRUD staff des messages candidat (e-mail/WhatsApp) liés aux devis — § consigne produit « créer et
    mettre à jour les messages ... depuis l'admin ». Une ligne par (school, key) ; absente => texte par
    défaut en dur (aucune régression avant configuration, cf. apps.admissions.services.DEFAULT_*)."""
    resource = "message_templates"
    queryset = MessageTemplate.objects.select_related("school")
    serializer_class = MessageTemplateSerializer
    filterset_fields = ["key"]
    search_fields = ["subject", "body"]

    @action(detail=False, methods=["get"])
    def keys(self, request):
        """Liste des clés possibles (MessageTemplate.KEYS) avec leur libellé et leurs variables disponibles —
        permet au formulaire de création de l'admin web de proposer un sélecteur de clé et d'afficher l'aide
        « variables disponibles » avant même la création d'un gabarit pour cette clé."""
        return Response([{"key": k, "label": label, "available_variables": AVAILABLE_VARIABLES.get(k, [])}
                         for k, label in MessageTemplate.KEYS])


class QuoteRejectReasonSerializer(BaseModelSerializer):
    school_name = serializers.CharField(source="school.commercial_name", read_only=True, default="")
    offer_label = serializers.CharField(source="get_offer_display", read_only=True)

    class Meta:
        model = QuoteRejectReason
        fields = "__all__"


class QuoteRejectReasonViewSet(ScopedModelViewSet):
    """CRUD staff des motifs de refus proposés dans le menu « Rejeter » du staff (web RejectMenu) — remplace
    la constante JS REJECT_REASONS comme source de vérité. `GET ?offer=theory_refresh` (filterset standard)
    permet au front de n'afficher que les motifs pertinents pour l'offre de la demande traitée."""
    resource = "quote_reject_reasons"
    queryset = QuoteRejectReason.objects.select_related("school")
    serializer_class = QuoteRejectReasonSerializer
    filterset_fields = ["offer"]
    search_fields = ["text"]


class RecyclingReminderSettingsSerializer(BaseModelSerializer):
    school_name = serializers.CharField(source="school.commercial_name", read_only=True, default="")

    class Meta:
        model = RecyclingReminderSettings
        fields = "__all__"


class RecyclingReminderSettingsViewSet(ScopedModelViewSet):
    """Une seule fiche par auto-école : la secrétaire/direction paramètre la relance depuis l'admin (§3.3)."""
    resource = "recycling_reminder_settings"
    queryset = RecyclingReminderSettings.objects.all()
    serializer_class = RecyclingReminderSettingsSerializer

    def perform_create(self, serializer):
        user = self.request.user
        school = user.school if user.role != AKWABA_ADMIN else serializer.validated_data.get("school")
        obj, _ = RecyclingReminderSettings.objects.update_or_create(school=school, defaults=serializer.validated_data)
        serializer.instance = obj


class IndividualQuoteSerializer(BaseModelSerializer):
    school_name = serializers.CharField(source="school.commercial_name", read_only=True, default="")
    price = serializers.DecimalField(max_digits=12, decimal_places=0, read_only=True)
    balance = serializers.DecimalField(max_digits=12, decimal_places=0, read_only=True)
    quote_pdf_url = serializers.SerializerMethodField()
    recycling_items_detail = RecyclingItemSerializer(source="recycling_items", many=True, read_only=True)
    payment_link = serializers.SerializerMethodField()

    def get_payment_link(self, q):
        """Lien de paiement sans connexion, pour le secrétariat (copie / renvoi). Jamais servi à un apprenant :
        les applications mobiles ne doivent pas afficher de lien vers un autre moyen de paiement."""
        req = self.context.get("request")
        if req is None or getattr(req.user, "role", "") == "learner":
            return None
        return services.payment_link(q) or None

    class Meta:
        model = IndividualQuote
        fields = "__all__"
        read_only_fields = ["status", "quote_pdf", "sent_channel", "sent_at", "quote_emailed_at", "quote_whatsapp_sent_at", "id_document_hash"]

    def get_quote_pdf_url(self, q):
        if not q.quote_pdf:
            return None
        req = self.context.get("request")
        return req.build_absolute_uri(q.quote_pdf.url) if req else q.quote_pdf.url

    def validate(self, attrs):
        offer = attrs.get("offer", getattr(self.instance, "offer", None))
        if offer == "extension":
            services.validate_extension(
                attrs.get("categories_held", getattr(self.instance, "categories_held", [])),
                attrs.get("categories_to_add", getattr(self.instance, "categories_to_add", [])),
                attrs.get("categories_expiry", getattr(self.instance, "categories_expiry", {})))
        if offer in ("theory_refresh", "practical_refresh") and not attrs.get("license_no", getattr(self.instance, "license_no", "")):
            raise ValidationError({"license_no": "Le numéro de permis de conduire existant est requis pour cette offre."})
        # Note : license_photo_front/license_photo_back (recto/verso du permis de conduire déjà détenu) ne sont
        # pertinentes que pour extension / theory_refresh / practical_refresh (pas new_license, le candidat
        # n'ayant alors pas encore de permis de conduire). Volontairement non bloquantes ici : la secrétaire peut les
        # redemander lors du traitement du dossier (cf. resubmit) sans empêcher le dépôt initial de la demande.
        return attrs


class IndividualQuoteViewSet(ScopedModelViewSet):
    """Traitement, côté secrétariat, des demandes de devis individuelles (§2-3)."""
    resource = "individual_quotes"
    queryset = IndividualQuote.objects.select_related("school", "organization").prefetch_related("recycling_items")
    serializer_class = IndividualQuoteSerializer
    include_global = True   # une demande non encore assignée (school=null) reste visible/assignable par le secrétariat
    filterset_fields = ["offer", "status", "organization"]
    search_fields = ["last_name", "first_name", "phone", "email", "license_no"]
    action_verbs = {"decide": "validate", "set_payment": "change", "negotiate_price": "change", "send": "print"}

    @action(detail=True, methods=["post"])
    def decide(self, request, pk=None):
        """Décision de la secrétaire suite à sa vérification MANUELLE de la base du ministère (§3.1/§3.3, hors système).
        Body : {"decision": "approved"|"rejected"|"correction_requested", "reject_reason"?, "correction_note"?}"""
        quote = self.get_object()
        decision = request.data.get("decision")
        if decision not in ("approved", "rejected", "correction_requested"):
            raise ValidationError({"decision": "Valeur attendue : approved, rejected ou correction_requested."})
        old = self._snapshot(quote)
        quote.status = decision
        if decision == "rejected":
            quote.reject_reason = request.data.get("reject_reason") or \
                "Nous sommes désolés de ne pas pouvoir répondre à votre attente car votre pièce d'identité est enregistrée ailleurs."
        elif decision == "correction_requested":
            quote.correction_note = request.data.get("correction_note") or services.default_correction_note(quote)
        quote.save(update_fields=["status", "reject_reason", "correction_note", "updated_at"])
        audit.log(request, "decide", quote, old=old, new=self._snapshot(quote))
        services.notify_quote_decision(quote)
        if decision == "approved":
            # §A — création automatique du compte candidat (vitrine publique, pas de collectivité) : silencieuse
            # côté réponse (pas de champ dédié) ; ne doit jamais faire échouer l'approbation elle-même, déjà
            # enregistrée ci-dessus.
            try:
                services.auto_create_account_for_quote(quote)
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    "Echec de la création automatique du compte pour le devis #%s", quote.pk)
        return Response(self.get_serializer(quote).data)

    @action(detail=True, methods=["post"])
    def resubmit(self, request, pk=None):
        """Côté staff : la secrétaire corrige et renvoie la MÊME demande pour le compte du candidat (pas de
        nouvelle fiche, cf. anti-doublon §3.1) — ex. appel téléphonique, ou candidat sans accès à son espace.
        Voir aussi MyQuoteResubmitView (candidat lui-même, depuis son espace, §A) qui applique la même liste
        de champs « offre » (services.RESUBMIT_FIELDS) en PLUS des champs d'identité, propres à cette action."""
        quote = self.get_object()
        if quote.status != "correction_requested":
            raise ValidationError({"detail": "Cette demande n'est pas en attente de correction."})
        services.apply_quote_resubmission(quote, request.data, extra_fields=("last_name", "first_name", "phone", "email"))
        quote.status = "submitted"
        quote.correction_note = ""
        quote.save()
        return Response(self.get_serializer(quote).data)

    @action(detail=True, methods=["post"])
    def set_payment(self, request, pk=None):
        """La secrétaire renseigne les montants payés (désactivé si le candidat relève d'une collectivité, §3.1)."""
        quote = self.get_object()
        if quote.organization_id:
            raise PermissionDenied("Candidat rattaché à une collectivité : accès complet prévu par la convention, pas de saisie individuelle.")
        amount = request.data.get("paid_amount")
        if amount is None:
            raise ValidationError({"paid_amount": "Montant requis."})
        quote.paid_amount = amount
        quote.save(update_fields=["paid_amount", "updated_at"])
        return Response(self.get_serializer(quote).data)

    @action(detail=True, methods=["post"])
    def negotiate_price(self, request, pk=None):
        """Le tarif peut être négocié ; il apparaît sur le PDF du devis (§3.1)."""
        quote = self.get_object()
        price = request.data.get("negotiated_price")
        if price is None:
            raise ValidationError({"negotiated_price": "Tarif requis."})
        quote.negotiated_price = price
        quote.save(update_fields=["negotiated_price", "updated_at"])
        return Response(self.get_serializer(quote).data)

    @action(detail=True, methods=["post"])
    def send(self, request, pk=None):
        """Envoi du devis PDF par e-mail ou WhatsApp, en un clic (§3.1/§3.2)."""
        quote = self.get_object()
        channel = request.data.get("channel")
        if channel not in ("email", "whatsapp"):
            raise ValidationError({"channel": "Choisir email ou whatsapp."})
        if channel == "email" and not quote.email:
            raise ValidationError({"channel": "Le candidat n'a pas d'e-mail renseigné."})
        if channel == "whatsapp" and not quote.phone:
            raise ValidationError({"channel": "Le candidat n'a pas de téléphone renseigné."})
        services.send_quote(quote, channel)
        audit.log(request, "send_quote", quote, new={"channel": channel})
        return Response(self.get_serializer(quote).data)


@api_view(["GET"])
@permission_classes([AllowAny])
def public_recycling_items(request):
    """§3.3 — catalogue des modules/packages de recyclage, pour le formulaire public de devis et l'achat
    à la carte côté candidat (web/mobile n'ont pas accès au CRUD staff /recycling-items/)."""
    school_id = request.query_params.get("school")
    kind = request.query_params.get("kind")
    qs = RecyclingItem.objects.filter(is_active=True)
    if school_id:
        qs = qs.filter(school_id=school_id)
    if kind:
        qs = qs.filter(kind=kind)
    return Response([{"id": i.id, "kind": i.kind, "label": i.label, "price": i.price,
                      "sessions_count": i.sessions_count, "duration_minutes": i.duration_minutes} for i in qs])


def _offer_type_config_public_payload(c):
    return {"id": c.id, "school": c.school_id, "offer": c.offer, "offer_label": c.get_offer_display(),
            "title": c.title or c.get_offer_display(), "description": c.description,
            "base_price": c.base_price, "features": c.features,
            "includes_courses": c.includes_courses, "includes_quizzes": c.includes_quizzes,
            "includes_exams": c.includes_exams}


@api_view(["GET"])
@permission_classes([AllowAny])
def public_offer_type_configs(request):
    """Contenu « ce qui est inclus » par type de demande, pour le formulaire public de devis (§2-3) —
    champs sûrs uniquement (pas de tarification interne négociée)."""
    school_id = request.query_params.get("school")
    qs = OfferTypeConfig.objects.filter(is_active=True)
    if school_id:
        qs = qs.filter(school_id=school_id)
    return Response([_offer_type_config_public_payload(c) for c in qs])


def _file_url(f, request=None):
    if not f:
        return None
    return request.build_absolute_uri(f.url) if request else f.url


def _quote_messages(q, learner):
    from apps.core.models import Notification
    if not learner.user_id:
        return []
    names = {"email": "E-mail", "sms": "SMS", "whatsapp": "WhatsApp", "push": "Notification push"}
    rows = Notification.objects.filter(user_id=learner.user_id, channel="inapp", ref=f"quote:{q.pk}")[:10]
    return [{"id": n.id, "title": n.title, "message": n.message, "created_at": n.created_at, "is_read": n.is_read,
             "sent_via": [names[c] for c in n.sent_via.split(",") if c in names]} for n in rows]


def _my_quote_row(q, cfg, learner, request=None):
    return {
        "id": q.id, "offer": q.offer, "offer_label": q.get_offer_display(), "status": q.status,
        "status_label": q.get_status_display(), "created_at": q.created_at,
        "base_price": q.base_price, "negotiated_price": q.negotiated_price, "price": q.price,
        "paid_amount": q.paid_amount, "balance": q.balance,
        "reject_reason": q.reject_reason, "correction_note": q.correction_note,
        "offer_type_config": _offer_type_config_public_payload(cfg) if cfg else None,
        "subscribed": learner_subscribed_to_offer(learner, q.offer),
        # Champs métier de la demande : nécessaires côté candidat pour pré-remplir le formulaire de
        # correction (« Corriger ma demande ») quand status == "correction_requested".
        "id_document_type": q.id_document_type, "id_document_no": q.id_document_no, "residence": q.residence,
        "license_no": q.license_no, "birth_date": q.birth_date, "partner_school": q.partner_school, "categories_requested": q.categories_requested,
        "categories_held": q.categories_held, "categories_expiry": q.categories_expiry,
        "categories_to_add": q.categories_to_add,
        "license_photo_front": _file_url(q.license_photo_front, request),
        "license_photo_back": _file_url(q.license_photo_back, request),
        "recycling_items": list(q.recycling_items.values_list("id", flat=True)),
        # Messages reçus pour cette demande (copie « Application » de l'e-mail / WhatsApp / SMS)
        "messages": _quote_messages(q, learner),
        "recycling_items_detail": [{"id": i.id, "label": i.label, "price": i.price, "kind": i.kind,
                                    "sessions_count": i.sessions_count, "duration_minutes": i.duration_minutes}
                                   for i in q.recycling_items.all()],
    }


class MyQuoteCreateSerializer(BaseModelSerializer):
    """§D — dépôt d'une nouvelle demande de devis par un candidat DÉJÀ authentifié, depuis l'écran « mes
    demandes » (pas besoin de quitter la session pour repasser par le formulaire public). Volontairement
    restreint aux champs propres à l'offre : l'identité (nom/prénom/téléphone/e-mail/école/apprenant) n'est
    jamais acceptée du client ici — elle est auto-remplie depuis le dossier Learner/User du candidat connecté
    par MyQuotesView.post, pour ne jamais faire confiance à une identité déclarée par un compte déjà authentifié."""

    class Meta:
        model = IndividualQuote
        fields = ["offer", "id_document_type", "id_document_no", "residence", "birth_date", "partner_school", "categories_requested",
                 "license_no", "categories_held", "categories_expiry", "categories_to_add",
                 "license_photo_front", "license_photo_back"]

    def validate(self, attrs):
        return services.validate_quote_request(attrs)


class MyQuotesView(APIView):
    """Écran « mes demandes » du candidat : consultation de ses devis individuels (chacun avec le paramétrage
    « ce qui est inclus », OfferTypeConfig, correspondant à son (school, offer)) et dépôt d'une nouvelle
    demande sans quitter la session (§D)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        learner = getattr(request.user, "learner_profile", None)
        if not learner:
            return Response([])
        quotes = IndividualQuote.objects.filter(learner=learner).select_related("school").prefetch_related("recycling_items")
        configs = {(c.school_id, c.offer): c for c in
                  OfferTypeConfig.objects.filter(is_active=True, school_id__in=[q.school_id for q in quotes])}
        return Response([_my_quote_row(q, configs.get((q.school_id, q.offer)), learner, request) for q in quotes])

    def post(self, request):
        """Dépôt authentifié (§D). Body : champs propres à l'offre uniquement (voir MyQuoteCreateSerializer) ;
        identité/rattachement auto-remplis depuis le dossier du candidat connecté. 201 + même forme qu'une
        ligne de GET /my-quotes/."""
        learner = getattr(request.user, "learner_profile", None)
        if not learner:
            raise PermissionDenied("Réservé aux candidats disposant d'un dossier apprenant.")
        ser = MyQuoteCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        quote = ser.save(
            learner=learner, school=learner.school, organization=learner.organization,
            last_name=learner.last_name or request.user.last_name,
            first_name=learner.first_name or request.user.first_name,
            phone=learner.phone or request.user.phone, email=learner.email or request.user.email,
        )
        recycling_ids = request.data.get("recycling_items") or []
        if recycling_ids:
            quote.recycling_items.set(RecyclingItem.objects.filter(pk__in=recycling_ids, school=quote.school))
        services.refresh_base_price(quote)   # modules de recyclage ou grille par catégorie
        services.backfill_learner_from_quote_data(learner, request.data)
        cfg = OfferTypeConfig.objects.filter(is_active=True, school_id=quote.school_id, offer=quote.offer).first()
        return Response(_my_quote_row(quote, cfg, learner, request), status=201)


class MyQuoteResubmitView(APIView):
    """§A — Écran « mes demandes » du candidat : correction et renvoi de SA PROPRE demande en attente de
    correction, sans passer par le staff (IndividualQuoteViewSet étant réservé au secrétariat, un candidat
    n'a aucun accès RBAC à cette ressource — cf. apps.admissions.views.IndividualQuoteViewSet.resubmit pour
    l'équivalent côté staff, qui partage la même liste de champs via services.apply_quote_resubmission).

    POST /api/my-quotes/<id>/resubmit/ — body : mêmes champs que services.RESUBMIT_FIELDS (+ recycling_items,
    liste d'ids). Jamais les champs d'identité (nom/téléphone/e-mail) : restent ceux du dossier Learner/User,
    comme pour POST /my-quotes/. 404 si la demande n'appartient pas au candidat connecté (jamais une demande
    d'un autre candidat, même l'existence n'est pas révélée) ; 400 si elle n'est pas en attente de correction.
    200 + même forme qu'une ligne de GET /my-quotes/."""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk=None):
        learner = getattr(request.user, "learner_profile", None)
        if not learner:
            raise PermissionDenied("Réservé aux candidats disposant d'un dossier apprenant.")
        try:
            quote = IndividualQuote.objects.get(pk=pk, learner=learner)
        except IndividualQuote.DoesNotExist:
            from django.http import Http404
            raise Http404
        if quote.status != "correction_requested":
            raise ValidationError({"detail": "Cette demande n'est pas en attente de correction."})
        services.apply_quote_resubmission(quote, request.data)
        quote.status = "submitted"
        quote.correction_note = ""
        quote.save()
        services.backfill_learner_from_quote_data(learner, request.data)
        cfg = OfferTypeConfig.objects.filter(is_active=True, school_id=quote.school_id, offer=quote.offer).first()
        return Response(_my_quote_row(quote, cfg, learner, request))


class PublicIndividualQuoteSerializer(BaseModelSerializer):
    class Meta:
        model = IndividualQuote
        exclude = ["status", "reject_reason", "correction_note", "base_price", "negotiated_price", "paid_amount",
                   "quote_pdf", "sent_channel", "sent_at", "id_document_hash", "recycling_items"]

    def validate(self, attrs):
        # Idem IndividualQuoteSerializer.validate : license_photo_front/back non bloquantes au dépôt public.
        return services.validate_quote_request(attrs)


class PublicIndividualQuoteView(APIView):
    """POST public (sans compte) depuis la vitrine — un formulaire par offre (§2-3)."""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"

    def post(self, request):
        ser = PublicIndividualQuoteSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        quote = ser.save()
        recycling_ids = request.data.get("recycling_items") or []
        if recycling_ids:
            quote.recycling_items.set(RecyclingItem.objects.filter(pk__in=recycling_ids, school=quote.school))
        services.refresh_base_price(quote)   # modules de recyclage ou grille par catégorie
        from apps.accounts.models import User
        recipients = User.objects.filter(role__in=["secretary", "director"], is_active=True)
        if quote.school_id:
            recipients = recipients.filter(school_id=quote.school_id)
        for u in recipients:
            notify(u, "individual_quote", "Nouvelle demande de devis",
                  f"{quote.first_name} {quote.last_name} — {quote.get_offer_display()}")
        return Response({"detail": "Demande enregistrée. Vous serez recontacté(e) après vérification.", "id": quote.id}, status=201)


@api_view(["GET"])
@permission_classes([AllowAny])
def public_engagement_sheet(request):
    """Téléchargement public de la fiche d'engagement (vitrine, écran d'inscription, e-mails)."""
    return services.engagement_pdf_response()


# --------------------------------------------------------------------------------------------------------
# Candidatures permis de conduire portées par une organisation (ex. opération CAFOP).
class PermitCandidateSerializer(BaseModelSerializer):
    organization_name = serializers.CharField(source="organization.name", read_only=True)
    category_bundle_label = serializers.CharField(source="get_category_bundle_display", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    has_id_document_file = serializers.SerializerMethodField()
    has_id_document_back_file = serializers.SerializerMethodField()
    has_birth_certificate_file = serializers.SerializerMethodField()

    class Meta:
        model = PermitCandidate
        fields = "__all__"
        read_only_fields = ["school", "price"]
        # Documents d'identité : jamais exposés en URL directe (média public) — téléchargement authentifié
        # et tracé uniquement, via les actions dédiées ci-dessous (comme les justificatifs de paiement).
        extra_kwargs = {"id_document_file": {"write_only": True}, "id_document_back_file": {"write_only": True},
                        "birth_certificate_file": {"write_only": True}}

    def get_has_id_document_file(self, o):
        return bool(o.id_document_file)

    def get_has_id_document_back_file(self, o):
        return bool(o.id_document_back_file)

    def get_has_birth_certificate_file(self, o):
        return bool(o.birth_certificate_file)


class PermitCandidateViewSet(ScopedModelViewSet):
    resource = "permit_candidates"
    queryset = PermitCandidate.objects.select_related("organization")
    serializer_class = PermitCandidateSerializer
    org_lookup = "organization"
    filterset_fields = ["organization", "category_bundle", "status"]
    search_fields = ["last_name", "first_name", "contact", "center"]
    action_verbs = {"id_document": "view", "id_document_back": "view", "birth_certificate": "view"}

    def get_queryset(self):
        qs = super().get_queryset()
        month = self.request.query_params.get("month")  # format AAAA-MM
        if month:
            try:
                year, m = (int(x) for x in month.split("-", 1))
                qs = qs.filter(created_at__year=year, created_at__month=m)
            except ValueError:
                pass
        return qs

    def _send_file(self, request, candidate, field, label, action_code):
        f = getattr(candidate, field)
        if not f:
            return Response({"detail": "Aucun fichier."}, status=404)
        # action_code : max 40 caractères (AuditLog.action), rester court plutôt que de reprendre le nom du champ.
        audit.log(request, action_code, candidate)
        return FileResponse(f.open("rb"), as_attachment=True, filename=f"{label}-{candidate.last_name}-{f.name.split('/')[-1]}")

    @action(detail=True, methods=["get"], url_path="id-document")
    def id_document(self, request, pk=None):
        """Pièce d'identité (recto), téléchargement authentifié et tracé."""
        return self._send_file(request, self.get_object(), "id_document_file", "recto", "download_permit_id_doc")

    @action(detail=True, methods=["get"], url_path="id-document-back")
    def id_document_back(self, request, pk=None):
        """Pièce d'identité (verso), téléchargement authentifié et tracé."""
        return self._send_file(request, self.get_object(), "id_document_back_file", "verso", "download_permit_id_back")

    @action(detail=True, methods=["get"], url_path="birth-certificate")
    def birth_certificate(self, request, pk=None):
        """Extrait de naissance, téléchargement authentifié et tracé."""
        return self._send_file(request, self.get_object(), "birth_certificate_file", "naissance", "download_permit_birth")


class OfferCategoryPriceSerializer(BaseModelSerializer):
    offer_label = serializers.CharField(source="get_offer_display", read_only=True)

    class Meta:
        model = OfferCategoryPrice
        fields = "__all__"
        validators = []   # unicité contrôlée ci-dessous, après normalisation de « categories » (BA -> AB)

    def validate_categories(self, value):
        raw = [c for c in (value or "").upper() if c not in " ,+-/"]
        if not raw or any(c not in LICENSE_LETTERS for c in raw):
            raise ValidationError("Lettres A, B, C, D ou E uniquement (ex. B, AB, BCDE).")
        return normalize_categories(raw)

    def validate(self, attrs):
        school = attrs.get("school") or getattr(self.instance, "school", None)
        request = self.context.get("request")
        if school is None and request is not None:
            school = request.user.school
        offer = attrs.get("offer", getattr(self.instance, "offer", None))
        cats = attrs.get("categories", getattr(self.instance, "categories", None))
        dup = OfferCategoryPrice.objects.filter(school=school, offer=offer, categories=cats)
        if self.instance:
            dup = dup.exclude(pk=self.instance.pk)
        if school and dup.exists():
            raise ValidationError({"categories": f"Un tarif existe déjà pour {cats} sur ce type de demande."})
        return attrs


class OfferCategoryPriceViewSet(ScopedModelViewSet):
    """Grille tarifaire des particuliers (nouveau permis / extension) par catégorie ou combinaison, gérée par la direction."""
    resource = "offer_category_prices"
    queryset = OfferCategoryPrice.objects.all()
    serializer_class = OfferCategoryPriceSerializer
    filterset_fields = ["offer", "is_active"]
    search_fields = ["categories", "description"]


@api_view(["GET"])
@permission_classes([AllowAny])
def public_quote_estimate(request):
    """Tarif catalogue affiché au candidat pendant qu'il remplit sa demande (web et mobile).
    GET ?school=<id>&offer=new_license|extension&categories=A,B -> {"price": 150000 | null, "lines": [...]}.
    price null = pas de tarif pour cette sélection : la demande reste « sur devis »."""
    cats = [c for c in (request.query_params.get("categories") or "").replace(",", "")]
    try:
        school_id = int(request.query_params.get("school") or 0)
    except ValueError:
        school_id = 0
    price, lines = services.category_price(school_id, request.query_params.get("offer"), cats)
    return Response({"price": price, "lines": lines})


class PermitBundleSerializer(BaseModelSerializer):
    code_label = serializers.CharField(source="get_code_display", read_only=True)
    organization_name = serializers.CharField(source="organization.name", read_only=True, default="")

    class Meta:
        model = PermitBundle
        fields = "__all__"

    def validate(self, attrs):
        org = attrs.get("organization", getattr(self.instance, "organization", None))
        school = attrs.get("school") or getattr(self.instance, "school", None)
        request = self.context.get("request")
        if school is None and request is not None:
            school = request.user.school
        if org and school and org.school_id != school.id:
            raise ValidationError({"organization": "Cette organisation n'appartient pas à cette auto-école."})
        code = attrs.get("code", getattr(self.instance, "code", None))
        if school and code:
            dup = PermitBundle.objects.filter(school=school, organization=org, code=code)
            if self.instance:
                dup = dup.exclude(pk=self.instance.pk)
            if dup.exists():
                raise ValidationError({"code": "Ce forfait existe déjà " + (f"pour {org.name}." if org else "(tarif par défaut).")})
        return attrs


class PermitBundleViewSet(ScopedModelViewSet):
    """Catalogue des forfaits (et tarifs) des candidatures groupées, géré par la direction depuis l'admin."""
    resource = "permit_bundles"
    queryset = PermitBundle.objects.select_related("organization")
    serializer_class = PermitBundleSerializer
    filterset_fields = ["organization", "code", "is_active"]
    search_fields = ["code", "description", "organization__name"]

    def list(self, request, *args, **kwargs):
        # Première ouverture de l'écran admin : on crée les 5 forfaits par défaut de l'auto-école s'il n'y en a aucun.
        PermitBundle.ensure_defaults(getattr(request.user, "school_id", None))
        return super().list(request, *args, **kwargs)


def _permit_bundle_payload(b):
    return {"code": b.code, "label": b.get_code_display(), "description": b.description, "price": b.price,
            "extra_fees_note": b.extra_fees_note}


@api_view(["GET"])
@permission_classes([AllowAny])
def public_permit_bundles(request):
    """Forfaits et tarifs proposés aux candidats d'une organisation (formulaire web et mobile, sans compte)."""
    from apps.organizations.models import Organization
    org = Organization.objects.filter(pk=request.query_params.get("organization") or 0, is_active=True).first()
    if not org:
        return Response({"detail": "Organisation introuvable."}, status=404)
    return Response([_permit_bundle_payload(b) for b in PermitBundle.effective_for(org)])


class PublicPermitCandidateSerializer(serializers.ModelSerializer):
    class Meta:
        model = PermitCandidate
        fields = ["organization", "last_name", "first_name", "center", "contact", "category_bundle",
                 "id_document_file", "id_document_back_file", "birth_certificate_file"]

    def validate(self, attrs):
        org = attrs["organization"]
        if not org.is_active:
            raise ValidationError({"organization": "Cette organisation n'accepte pas de candidatures."})
        bundle = next((b for b in PermitBundle.effective_for(org) if b.code == attrs["category_bundle"]), None)
        if not bundle:
            raise ValidationError({"category_bundle": "Ce forfait n'est pas proposé pour cette organisation."})
        attrs["price"] = bundle.price
        return attrs


class PublicPermitCandidateView(APIView):
    """POST public (sans compte) depuis la vitrine — inscription groupée portée par une organisation (CAFOP…)."""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"

    def post(self, request):
        ser = PublicPermitCandidateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        org = ser.validated_data["organization"]
        candidate = ser.save(school=org.school)  # price résolu dans validate() depuis le catalogue PermitBundle
        from apps.accounts.models import User
        recipients = User.objects.filter(role__in=["secretary", "director"], is_active=True, school_id=org.school_id)
        for u in recipients:
            notify(u, "individual_quote", "Nouvelle candidature permis de conduire (organisation)",
                  f"{candidate.first_name} {candidate.last_name} — {org.name} — {candidate.get_category_bundle_display()}")
        return Response({"detail": "Candidature enregistrée. Vous serez recontacté(e) par l'auto-école.", "id": candidate.id}, status=201)
