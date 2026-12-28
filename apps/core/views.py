from rest_framework import serializers
from rest_framework.decorators import action, api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from apps.core.permissions import AKWABA_ADMIN
from apps.core.viewsets import BaseModelSerializer, ScopedModelViewSet

from .models import ALERT_EVENTS, DEFAULT_ALERT_CHANNELS, AlertSetting, AuditLog, ContactMessage, Notification


class AuditLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = AuditLog
        fields = "__all__"


class AuditLogViewSet(ScopedModelViewSet):
    """Journal d'audit en lecture seule (admin Akwaba : tout ; directeur : son auto-école)."""
    resource = "audit"
    queryset = AuditLog.objects.all()
    serializer_class = AuditLogSerializer
    school_lookup = "school_id"
    http_method_names = ["get", "head", "options"]
    filterset_fields = ["action", "model", "user", "object_id"]
    search_fields = ["user_label", "object_repr", "action", "model"]


class NotificationSerializer(serializers.ModelSerializer):
    sent_via_labels = serializers.SerializerMethodField()
    web_action = serializers.SerializerMethodField()

    class Meta:
        model = Notification
        fields = "__all__"
        read_only_fields = ["user", "channel", "event", "title", "message", "created_at", "status", "ref", "sent_via"]

    def get_sent_via_labels(self, n):
        names = {"email": "E-mail", "sms": "SMS", "whatsapp": "WhatsApp", "push": "Notification push"}
        return [names[c] for c in (n.sent_via or "").split(",") if c in names]

    def get_web_action(self, n):
        """Bouton affiché par le SITE seulement (l'application mobile l'ignore : pas de renvoi vers un autre moyen
        de paiement dans les applications des stores)."""
        if n.ref.startswith("quote:") and n.event == "quote_quoted":
            from apps.admissions.models import IndividualQuote
            from apps.admissions.services import payment_link
            q = IndividualQuote.objects.filter(pk=n.ref.split(":", 1)[1]).first()
            url = payment_link(q) if q else ""
            return {"label": "Payer en ligne", "url": url} if url else None
        if n.event in ("installment_due_soon", "installment_late", "payment_reminder"):
            return {"label": "Payer mon échéance", "url": "/my-subscription"}
        return None


class NotificationViewSet(ScopedModelViewSet):
    resource = "notifications"
    queryset = Notification.objects.all()
    serializer_class = NotificationSerializer
    http_method_names = ["get", "patch", "post", "head", "options"]
    action_verbs = {"mark_all_read": "view", "unread_count": "view"}
    filterset_fields = ["is_read", "event", "channel"]

    def get_queryset(self):
        qs = Notification.objects.filter(user=self.request.user)
        # Par défaut : la copie « Application » seulement (une ligne par message, pas une par canal)
        if not self.request.query_params.get("channel"):
            qs = qs.filter(channel="inapp")
        return qs

    def create(self, request, *args, **kwargs):
        return Response(status=405)

    @action(detail=False, methods=["post"], url_path="mark-all-read")
    def mark_all_read(self, request):
        n = self.get_queryset().filter(is_read=False).update(is_read=True)
        return Response({"updated": n})

    @action(detail=False, methods=["get"], url_path="unread-count")
    def unread_count(self, request):
        return Response({"count": self.get_queryset().filter(is_read=False).count()})


class PushDeviceView(APIView):
    """POST /api/push-devices/ {token, platform} : enregistre le téléphone de l'utilisateur connecté.
    POST /api/push-devices/unregister/ {token} : à la déconnexion.
    POST /api/push-devices/test/ : push d'essai vers ses propres téléphones.
    GET /api/push-devices/status/ (direction) : fournisseur réglé et nombre de téléphones enregistrés."""
    permission_classes = [IsAuthenticated]

    def get(self, request, step=None):
        from .models import PushDevice
        from . import push
        if step != "status" or getattr(request.user, "role", "") not in ("akwaba_admin", "director"):
            return Response(status=404)
        qs = PushDevice.objects.filter(is_active=True)
        if request.user.role != "akwaba_admin":
            qs = qs.filter(user__school_id=request.user.school_id)
        return Response({"configured": push.is_configured(), "devices": qs.count(),
                         "users": qs.values("user").distinct().count(), "mine": push.has_device(request.user)})

    def post(self, request, step=None):
        from .models import PushDevice
        from . import push
        token = str(request.data.get("token", "")).strip()
        if step == "test":
            status = push.send(request.user, "Notification de test",
                               "Les notifications push de l'auto-école arrivent bien sur ce téléphone.", event="test")
            msg = {"sent": "Notification envoyée.", "logged": "Aucun fournisseur réglé (PUSH_PROVIDER=log) : message seulement journalisé.",
                   "failed": "Aucun téléphone enregistré pour votre compte : connectez-vous une fois dans l'application et acceptez les notifications."}[status]
            return Response({"status": status, "detail": msg})
        if not token or len(token) > 255 or not token.startswith(("ExponentPushToken[", "ExpoPushToken[")):
            return Response({"token": "Jeton de notification invalide."}, status=400)
        if step == "unregister":
            PushDevice.objects.filter(token=token, user=request.user).update(is_active=False)
            return Response({"ok": True})
        if step:
            return Response(status=404)
        platform = request.data.get("platform") if request.data.get("platform") in ("android", "ios") else "android"
        PushDevice.objects.update_or_create(token=token, defaults={"user": request.user, "platform": platform, "is_active": True})
        return Response({"ok": True}, status=201)


ALL_CHANNELS = [("inapp", "Application"), ("email", "E-mail"), ("sms", "SMS"), ("whatsapp", "WhatsApp"), ("push", "Push")]


class AlertSettingSerializer(BaseModelSerializer):
    class Meta:
        model = AlertSetting
        fields = "__all__"


class AlertSettingViewSet(ScopedModelViewSet):
    """Paramétrage, depuis l'espace admin, de l'activation et des canaux de diffusion de CHAQUE type d'alerte."""
    resource = "alert_settings"
    queryset = AlertSetting.objects.all()
    serializer_class = AlertSettingSerializer
    include_global = True
    filterset_fields = ["event", "is_active", "school"]
    action_verbs = {"registry": "view", "set": "change"}

    @action(detail=False, methods=["get"])
    def registry(self, request):
        """Tous les types d'alerte connus, fusionnés avec le réglage effectif (école > global > défaut du code)."""
        school_id = request.query_params.get("school") or getattr(request.user, "school_id", None)
        rows = []
        for event, label in ALERT_EVENTS:
            qs = AlertSetting.objects.filter(event=event)
            setting = (qs.filter(school_id=school_id).first() if school_id else None) or qs.filter(school__isnull=True).first()
            rows.append({
                "event": event, "label": label,
                "channels": (setting.channels if setting else DEFAULT_ALERT_CHANNELS.get(event, ["inapp"])),
                "is_active": setting.is_active if setting else True,
                "source": "school" if (setting and setting.school_id) else ("global" if setting else "default"),
                "id": setting.id if setting else None,
                "subject": setting.subject if setting else "", "body": setting.body if setting else "",
            })
        return Response({"channels": ALL_CHANNELS, "events": rows})

    @action(detail=False, methods=["post"])
    def set(self, request):
        """Upsert : {"event": ..., "channels": [...], "is_active": true, "school"?: id (vide = réglage global)}."""
        event = request.data.get("event")
        if event not in dict(ALERT_EVENTS):
            return Response({"event": "Type d'alerte inconnu."}, status=400)
        school_id = request.data.get("school")
        if school_id is None and request.user.role != AKWABA_ADMIN:
            school_id = request.user.school_id   # un directeur ne paramètre que sa propre auto-école
        obj, _ = AlertSetting.objects.update_or_create(
            school_id=school_id, event=event,
            defaults={"channels": request.data.get("channels") or [], "is_active": bool(request.data.get("is_active", True)),
                      "subject": str(request.data.get("subject") or "")[:200], "body": str(request.data.get("body") or "")[:4000]})
        return Response(self.get_serializer(obj).data)


@api_view(["GET"])
@permission_classes([AllowAny])
def app_version(request):
    """Version de l'application mobile : le téléphone la compare à la sienne pour notifier l'utilisateur d'une
    mise à jour (facultative si < latest, obligatoire si < min). Réglée par les variables d'environnement APP_*."""
    from django.conf import settings
    ios = request.query_params.get("platform") == "ios"
    return Response({
        "latest_version": settings.APP_LATEST_VERSION, "min_version": settings.APP_MIN_VERSION,
        "store_url": (settings.APP_STORE_URL_IOS if ios else settings.APP_STORE_URL_ANDROID) or settings.APP_STORE_URL_ANDROID,
        "message": settings.APP_UPDATE_MESSAGE,
    })


class ContactMessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ContactMessage
        fields = "__all__"
        read_only_fields = ["school", "name", "email", "phone", "subject", "message", "source", "created_at"]


class ContactMessageViewSet(ScopedModelViewSet):
    """Messages reçus via « Nous contacter » : consultation et marquage « traité » par le secrétariat."""
    resource = "contact_messages"
    queryset = ContactMessage.objects.all()
    serializer_class = ContactMessageSerializer
    http_method_names = ["get", "patch", "delete", "head", "options"]
    filterset_fields = ["is_handled", "source"]
    search_fields = ["name", "email", "phone", "subject", "message"]


class PublicContactSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=150)
    email = serializers.EmailField(required=False, allow_blank=True, default="")
    phone = serializers.CharField(max_length=30, required=False, allow_blank=True, default="")
    subject = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    message = serializers.CharField(max_length=4000)
    source = serializers.ChoiceField(choices=["web", "mobile"], required=False, default="web")
    website = serializers.CharField(required=False, allow_blank=True, default="")   # piège anti-robots : doit rester vide

    def validate(self, a):
        if not a.get("email") and not a.get("phone"):
            raise serializers.ValidationError({"email": "Indiquez un e-mail ou un numéro de téléphone pour que nous puissions vous répondre."})
        if len(a["message"].strip()) < 10:
            raise serializers.ValidationError({"message": "Votre message est trop court."})
        return a


@api_view(["POST"])
@permission_classes([AllowAny])
@authentication_classes([])
@throttle_classes([ScopedRateThrottle])
def public_contact(request):
    """Formulaire « Nous contacter » (sans compte) : enregistre le message et prévient le secrétariat."""
    ser = PublicContactSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    d = ser.validated_data
    if d["website"]:   # robot : on répond « ok » sans rien enregistrer
        return Response({"detail": "Message envoyé."}, status=201)
    from apps.accounts.models import User
    from apps.core.notify import notify
    from apps.schools.models import School
    school = School.objects.filter(is_active=True).order_by("id").first()
    msg = ContactMessage.objects.create(school=school, name=d["name"].strip(), email=d["email"], phone=d["phone"], subject=d["subject"].strip(),
                                        message=d["message"].strip(), source=d["source"])
    staff = User.objects.filter(role__in=["secretary", "director"], is_active=True)
    if school:
        staff = staff.filter(school=school)
    for u in staff:
        notify(u, "contact_message", "Nouveau message de contact", f"{msg.name} ({msg.email or msg.phone}) — {msg.subject or msg.message[:80]}")
    return Response({"detail": "Merci ! Votre message a bien été envoyé. Nous vous répondrons très vite."}, status=201)


public_contact.cls.throttle_scope = "auth"
