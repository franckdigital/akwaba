"""API du module de caisse : comptes, caisses, sessions, mouvements, remboursements, transferts, reçus, rapports."""
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core import audit
from apps.core.permissions import AKWABA_ADMIN, CASH_PERMS, CASH_PERM_DEFAULTS, RBACPermission, allowed, cash_can
from apps.core.viewsets import BaseModelSerializer, ScopedModelViewSet, scope_queryset

from . import cash_receipts, cash_reports, cash_services
from .models import (CashMovement, CashPermission, CashRegister, CashSession, ExpenseCategory, FinanceSettings, FinancialAccount,
                     MobileMoneyFeeRule, Receipt, Refund, ReminderLog, RevenueCategory, Transfer)


def need(user, key, message=None):
    if not cash_can(user, key):
        raise PermissionDenied(message or "Vous n'avez pas l'autorisation d'effectuer cette opération.")


def user_school(request, data=None):
    """École cible d'une écriture : celle de l'utilisateur (l'admin Akwaba doit préciser `school`)."""
    u = request.user
    if u.role != AKWABA_ADMIN:
        return u.school
    from apps.schools.models import School
    sid = (data or request.data).get("school")
    if not sid:
        raise ValidationError({"school": "Précisez l'auto-école."})
    return School.objects.get(pk=sid)


# --------------------------------------------------------------------------- configuration (comptes, catégories, frais, seuils)
class FinancialAccountSerializer(BaseModelSerializer):
    balance = serializers.DecimalField(max_digits=14, decimal_places=0, read_only=True)
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)

    class Meta:
        model = FinancialAccount
        fields = "__all__"


class FinancialAccountViewSet(ScopedModelViewSet):
    resource = "financial_accounts"
    queryset = FinancialAccount.objects.all()
    serializer_class = FinancialAccountSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]   # un compte ne se supprime pas : on le désactive
    filterset_fields = ["kind", "is_active", "operator"]
    search_fields = ["label", "identifier", "holder"]


class CashRegisterSerializer(BaseModelSerializer):
    account_label = serializers.CharField(source="account.label", read_only=True)
    balance = serializers.DecimalField(source="account.balance", max_digits=14, decimal_places=0, read_only=True)
    open_session = serializers.SerializerMethodField()
    suggested_opening = serializers.SerializerMethodField()

    class Meta:
        model = CashRegister
        fields = "__all__"
        extra_kwargs = {"account": {"required": False}}

    def get_open_session(self, r):
        s = r.sessions.filter(status="open").select_related("cashier").first()
        return {"id": s.pk, "cashier": s.cashier_id, "cashier_name": str(s.cashier)} if s else None

    def get_suggested_opening(self, r):
        last = r.sessions.filter(status__in=["closed", "validated"]).exclude(counted_amount__isnull=True).order_by("-closed_at").first()
        return int(last.counted_amount) if last else int(r.account.balance)

    def create(self, validated):
        if not validated.get("account"):
            validated["account"] = FinancialAccount.objects.create(school=validated["school"], label=validated["name"], kind="cash")
        return super().create(validated)


class CashRegisterViewSet(ScopedModelViewSet):
    resource = "cash_registers"
    queryset = CashRegister.objects.select_related("account")
    serializer_class = CashRegisterSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]
    filterset_fields = ["is_active", "agency"]


def simple_serializer(model, **extra):
    """Sérialiseur générique. Les contraintes d'unicité (école + libellé…) sont vérifiées dans validate() car le validateur
    DRF rendrait `school` obligatoire alors qu'il est imposé côté serveur."""
    from django.db.models import UniqueConstraint
    meta = type("Meta", (), {"model": model, "fields": "__all__", "validators": []})
    uniques = [c.fields for c in model._meta.constraints if isinstance(c, UniqueConstraint)]

    def validate(self, attrs):
        req = self.context.get("request")
        school_id = getattr(getattr(req, "user", None), "school_id", None) or getattr(attrs.get("school"), "pk", None)
        for fields in uniques:
            others = [f for f in fields if f != "school"]
            if all(f in attrs for f in others):
                qs = model.objects.filter(school_id=school_id, **{f: attrs[f] for f in others})
                if self.instance is not None:
                    qs = qs.exclude(pk=self.instance.pk)
                if qs.exists():
                    raise serializers.ValidationError({others[0]: "Existe déjà."})
        return attrs
    return type(model.__name__ + "Serializer", (BaseModelSerializer,), {"Meta": meta, "validate": validate, **extra})


class RevenueCategoryViewSet(ScopedModelViewSet):
    resource = "revenue_categories"
    queryset = RevenueCategory.objects.all()
    serializer_class = simple_serializer(RevenueCategory)
    http_method_names = ["get", "post", "patch", "head", "options"]
    filterset_fields = ["is_active"]
    search_fields = ["label"]


class ExpenseCategoryViewSet(ScopedModelViewSet):
    resource = "expense_categories"
    queryset = ExpenseCategory.objects.all()
    serializer_class = simple_serializer(ExpenseCategory)
    http_method_names = ["get", "post", "patch", "head", "options"]
    filterset_fields = ["is_active"]
    search_fields = ["label"]


class FeeRuleViewSet(ScopedModelViewSet):
    resource = "fee_rules"
    queryset = MobileMoneyFeeRule.objects.select_related("account")
    serializer_class = simple_serializer(MobileMoneyFeeRule, method_label=serializers.CharField(source="get_method_display", read_only=True))
    http_method_names = ["get", "post", "patch", "head", "options"]


class FinanceSettingsViewSet(mixins.ListModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    """Seuils de la direction : GET renvoie (et crée au besoin) la fiche de l'auto-école ; PATCH /{id}/ la modifie."""
    permission_classes = [IsAuthenticated, RBACPermission]
    resource = "finance_settings"
    serializer_class = simple_serializer(FinanceSettings)
    queryset = FinanceSettings.objects.all()
    http_method_names = ["get", "patch", "head", "options"]

    def get_queryset(self):
        return scope_queryset(super().get_queryset(), self.request.user, self)

    def list(self, request, *args, **kwargs):
        if request.user.school_id:
            cash_services.settings_for(request.user.school)
        return super().list(request, *args, **kwargs)

    def perform_update(self, serializer):
        old = self.get_serializer(serializer.instance).data
        inst = serializer.save()
        audit.log(self.request, "update_finance_settings", inst, old=old, new=self.get_serializer(inst).data)


# --------------------------------------------------------------------------- droits fins individuels
class CashPermissionView(APIView):
    """GET : droits de caisse de chaque utilisateur de l'école ; PUT {user, overrides:{clé: true|false|null}}."""
    permission_classes = [IsAuthenticated]

    def _check(self, request):
        if not allowed(request.user, "cash_permissions", "view") or request.user.role not in (AKWABA_ADMIN, "director", "finance_manager"):
            raise PermissionDenied("Réservé à l'administration.")

    def get(self, request):
        self._check(request)
        from apps.accounts.models import User
        users = User.objects.filter(is_active=True).exclude(role__in=["learner", "instructor"])
        if request.user.role != AKWABA_ADMIN:
            users = users.filter(school_id=request.user.school_id)
        out = []
        for u in users.exclude(role__startswith="org_"):
            ov = getattr(getattr(u, "cash_permission", None), "overrides", {}) or {}
            out.append({"user": u.pk, "name": f"{u.first_name} {u.last_name}".strip() or u.email, "role": u.role,
                        "defaults": sorted(CASH_PERM_DEFAULTS.get(u.role, set())), "overrides": ov,
                        "effective": {k: cash_can(u, k) for k, _ in CASH_PERMS}})
        return Response({"permissions": [{"key": k, "label": v} for k, v in CASH_PERMS], "users": out})

    def put(self, request):
        self._check(request)
        from apps.accounts.models import User
        target = User.objects.filter(pk=request.data.get("user")).first()
        if target is None or (request.user.role != AKWABA_ADMIN and target.school_id != request.user.school_id):
            raise ValidationError({"user": "Utilisateur introuvable."})
        valid = {k for k, _ in CASH_PERMS}
        overrides = {k: bool(v) for k, v in (request.data.get("overrides") or {}).items() if k in valid and v is not None}
        obj, _ = CashPermission.objects.get_or_create(user=target)
        old = dict(obj.overrides or {})
        obj.overrides = overrides
        obj.save()
        audit.log(request, "update_cash_permissions", obj, old=old, new=overrides, school_id=target.school_id)
        return Response({"user": target.pk, "overrides": overrides, "effective": {k: cash_can(target, k) for k, _ in CASH_PERMS}})


# --------------------------------------------------------------------------- sessions de caisse
class CashSessionSerializer(BaseModelSerializer):
    register_name = serializers.CharField(source="register.name", read_only=True)
    cashier_name = serializers.SerializerMethodField()
    live = serializers.SerializerMethodField()

    class Meta:
        model = CashSession
        fields = "__all__"

    def get_cashier_name(self, s):
        return f"{s.cashier.first_name} {s.cashier.last_name}".strip() or s.cashier.email

    def get_live(self, s):
        return cash_services.session_totals(s) if s.status == "open" else s.totals


class CashSessionViewSet(ScopedModelViewSet):
    resource = "cash_sessions"
    queryset = CashSession.objects.select_related("register", "cashier")
    serializer_class = CashSessionSerializer
    http_method_names = ["get", "post", "head", "options"]
    action_verbs = {"open": "create", "close": "create", "current": "view", "validate": "create", "reject": "create",
                    "reopen": "create", "movements": "view", "summary": "view"}
    filterset_fields = ["status", "register", "cashier"]

    def get_queryset(self):
        qs = super().get_queryset()
        u = self.request.user
        if not cash_can(u, "view_others") and u.role != AKWABA_ADMIN:
            qs = qs.filter(cashier=u)   # un caissier ne voit que sa propre caisse
        return qs

    def create(self, request, *args, **kwargs):
        raise PermissionDenied("Utilisez /cash/sessions/open/.")

    @action(detail=False, methods=["post"])
    def open(self, request):
        need(request.user, "open_register")
        reg = CashRegister.objects.filter(pk=request.data.get("register")).first()
        if reg is None:
            raise ValidationError({"register": "Caisse introuvable."})
        s = cash_services.open_session(request.user, reg, request.data.get("opening_amount", 0), request.data.get("comment", ""))
        audit.log(request, "open_cash_session", s, new={"register": reg.name, "opening_amount": str(s.opening_amount)})
        return Response(self.get_serializer(s).data, status=201)

    @action(detail=False, methods=["post"])
    def close(self, request):
        need(request.user, "close_register")
        sid = request.data.get("session")
        s = (CashSession.objects.filter(pk=sid) if sid else CashSession.objects.filter(cashier=request.user, status="open")).first()
        if s is None or (request.user.role != AKWABA_ADMIN and s.school_id != request.user.school_id):
            raise ValidationError({"session": "Aucune caisse ouverte."})
        if request.data.get("counted_amount") in (None, ""):
            raise ValidationError({"counted_amount": "Saisissez le montant réellement compté."})
        s = cash_services.close_session(s, request.user, request.data.get("counted_amount"),
                                        request.data.get("gap_justification", ""), request.data.get("comment", ""))
        audit.log(request, "close_cash_session", s, new={"expected": str(s.expected_amount), "counted": str(s.counted_amount), "gap": str(s.gap)})
        return Response(self.get_serializer(s).data)

    @action(detail=False, methods=["get"])
    def current(self, request):
        s = cash_services.open_session_for(request.user)
        return Response(self.get_serializer(s).data if s else None)

    @action(detail=True, methods=["get"])
    def movements(self, request, pk=None):
        s = self.get_object()
        return Response(MovementSerializer(s.movements.select_related("account", "created_by"), many=True).data)

    @action(detail=True, methods=["post"])
    def validate(self, request, pk=None):
        need(request.user, "validate_ops")
        s = cash_services.review_session(self.get_object(), request.user, True, request.data.get("comment", ""))
        audit.log(request, "validate_cash_session", s)
        return Response(self.get_serializer(s).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        need(request.user, "validate_ops")
        s = cash_services.review_session(self.get_object(), request.user, False, request.data.get("comment", ""))
        audit.log(request, "reject_cash_session", s, new={"comment": s.review_comment})
        return Response(self.get_serializer(s).data)

    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        need(request.user, "validate_ops", "Réouverture exceptionnelle réservée aux responsables habilités.")
        s = cash_services.reopen_session(self.get_object(), request.user, request.data.get("reason", ""))
        audit.log(request, "reopen_cash_session", s, new={"reason": request.data.get("reason", "")})
        return Response(self.get_serializer(s).data)


class MovementSerializer(serializers.ModelSerializer):
    account_label = serializers.CharField(source="account.label", read_only=True)
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = CashMovement
        fields = "__all__"

    def get_created_by_name(self, m):
        return (f"{m.created_by.first_name} {m.created_by.last_name}".strip() or m.created_by.email) if m.created_by else ""


class CashMovementViewSet(ScopedModelViewSet):
    """Journal des mouvements : lecture seule (aucune modification ni suppression possible)."""
    resource = "cash_movements"
    queryset = CashMovement.objects.select_related("account", "created_by")
    serializer_class = MovementSerializer
    http_method_names = ["get", "head", "options"]
    filterset_fields = ["account", "session", "direction", "reason", "payment", "expense"]
    search_fields = ["reference", "note"]


# --------------------------------------------------------------------------- remboursements / transferts
class RefundSerializer(BaseModelSerializer):
    payment_ref = serializers.CharField(source="payment.txn_ref", read_only=True)
    payment_amount = serializers.DecimalField(source="payment.amount", max_digits=12, decimal_places=0, read_only=True)
    learner_name = serializers.CharField(source="payment.invoice.learner.full_name", read_only=True, default="")
    requested_by_name = serializers.SerializerMethodField()

    class Meta:
        model = Refund
        fields = "__all__"
        read_only_fields = ["status", "requested_by", "validated_by", "refund_date", "reference", "review_comment"]

    def get_requested_by_name(self, r):
        return str(r.requested_by) if r.requested_by else ""


class RefundViewSet(ScopedModelViewSet):
    resource = "refunds"
    queryset = Refund.objects.select_related("payment__invoice__learner", "requested_by")
    serializer_class = RefundSerializer
    http_method_names = ["get", "post", "head", "options"]
    action_verbs = {"approve": "create", "reject": "create"}
    filterset_fields = ["status", "payment"]
    search_fields = ["reference", "reason", "payment__txn_ref"]

    def create(self, request, *args, **kwargs):
        need(request.user, "refund", "Vous n'êtes pas autorisé à demander un remboursement.")
        from .models import Payment
        p = Payment.objects.filter(pk=request.data.get("payment")).first()
        if p is None or (request.user.role != AKWABA_ADMIN and p.school_id != request.user.school_id):
            raise ValidationError({"payment": "Paiement introuvable."})
        account = FinancialAccount.objects.filter(pk=request.data.get("account"), school=p.school).first() if request.data.get("account") else None
        r = cash_services.request_refund(p, request.user, request.data.get("amount", 0), request.data.get("reason", ""),
                                         request.data.get("method", "cash"), account)
        audit.log(request, "request_refund", r, new={"amount": str(r.amount), "payment": p.txn_ref, "reason": r.reason})
        return Response(self.get_serializer(r).data, status=201)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        need(request.user, "validate_refund", "Vous n'êtes pas autorisé à valider un remboursement.")
        r = cash_services.approve_refund(self.get_object(), request.user)
        audit.log(request, "approve_refund", r, new={"amount": str(r.amount)})
        return Response(self.get_serializer(r).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        need(request.user, "validate_refund", "Vous n'êtes pas autorisé à rejeter un remboursement.")
        r = cash_services.reject_refund(self.get_object(), request.user, request.data.get("comment", ""))
        audit.log(request, "reject_refund", r, new={"comment": r.review_comment})
        return Response(self.get_serializer(r).data)


class TransferSerializer(BaseModelSerializer):
    source_label = serializers.CharField(source="source.label", read_only=True)
    destination_label = serializers.CharField(source="destination.label", read_only=True)

    class Meta:
        model = Transfer
        fields = "__all__"
        read_only_fields = ["status", "initiated_by", "validated_by", "reference", "review_comment"]


class TransferViewSet(ScopedModelViewSet):
    resource = "transfers"
    queryset = Transfer.objects.select_related("source", "destination")
    serializer_class = TransferSerializer
    http_method_names = ["get", "post", "head", "options"]
    action_verbs = {"validate": "create", "reject": "create"}
    filterset_fields = ["status", "source", "destination"]

    def create(self, request, *args, **kwargs):
        school = user_school(request)
        ser = self.get_serializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        t = cash_services.create_transfer(request.user, school, d["source"], d["destination"], d["amount"], d["reason"], d.get("date"))
        audit.log(request, "create_transfer", t, new={"amount": str(t.amount), "source": str(t.source), "destination": str(t.destination)})
        return Response(self.get_serializer(t).data, status=201)

    @action(detail=True, methods=["post"])
    def validate(self, request, pk=None):
        need(request.user, "validate_ops")
        t = cash_services.validate_transfer(self.get_object(), request.user)
        audit.log(request, "validate_transfer", t)
        return Response(self.get_serializer(t).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        need(request.user, "validate_ops")
        t = cash_services.reject_transfer(self.get_object(), request.user, request.data.get("comment", ""))
        audit.log(request, "reject_transfer", t, new={"comment": t.review_comment})
        return Response(self.get_serializer(t).data)


# --------------------------------------------------------------------------- reçus
class ReceiptSerializer(BaseModelSerializer):
    payment_ref = serializers.CharField(source="payment.txn_ref", read_only=True)
    learner_name = serializers.CharField(source="payment.invoice.learner.full_name", read_only=True, default="")
    method = serializers.CharField(source="payment.method", read_only=True)

    class Meta:
        model = Receipt
        fields = "__all__"


class ReceiptViewSet(ScopedModelViewSet):
    resource = "receipts"
    queryset = Receipt.objects.select_related("payment__invoice__learner", "school")
    serializer_class = ReceiptSerializer
    learner_lookup = "payment__invoice__learner__user"
    http_method_names = ["get", "post", "head", "options"]
    action_verbs = {"pdf": "print", "send": "print"}
    filterset_fields = ["status", "payment"]
    search_fields = ["number", "payment__txn_ref", "payment__reference", "payment__invoice__learner__last_name", "payment__invoice__learner__matricule"]

    def create(self, request, *args, **kwargs):
        raise PermissionDenied("Les reçus sont émis automatiquement à la confirmation d'un paiement.")

    @action(detail=True, methods=["get"])
    def pdf(self, request, pk=None):
        """?duplicata=1 : réimpression marquée DUPLICATA ; ?format=thermal&width=58|80 : ticket de caisse."""
        r = self.get_object()
        duplicata = request.query_params.get("duplicata") in ("1", "true") or r.print_count > 0
        if request.query_params.get("format") == "thermal":
            data = cash_receipts.receipt_thermal_pdf(r, request.query_params.get("width", 80), duplicata)
        else:
            data = cash_receipts.receipt_pdf(r, duplicata)
        r.print_count += 1
        r.save(update_fields=["print_count", "updated_at"])
        audit.log(request, "print_receipt" if not duplicata else "reprint_receipt", r)
        resp = HttpResponse(data, content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{r.number}.pdf"'
        return resp

    @action(detail=True, methods=["post"])
    def send(self, request, pk=None):
        r = self.get_object()
        channel = request.data.get("channel", "email")
        if channel not in ("email", "whatsapp"):
            raise ValidationError({"channel": "email ou whatsapp."})
        ok = cash_receipts.send_receipt(r, channel, request.data.get("to") or None)
        if not ok:
            raise ValidationError({"detail": "Aucune adresse / aucun numéro de destination."})
        audit.log(request, "send_receipt", r, new={"channel": channel})
        return Response({"sent": True})


class PublicReceiptVerifyView(APIView):
    """Vérification publique d'un reçu via son QR code."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, code):
        r = Receipt.objects.filter(verification_code=code).select_related("payment__invoice__learner", "school").first()
        if r is None:
            return Response({"valid": False, "detail": "Reçu introuvable."}, status=404)
        learner = r.payment.invoice.learner
        return Response({"valid": r.status == "valid", "status": r.status, "number": r.number, "amount": int(r.amount),
                         "date": r.created_at, "school": str(r.school),
                         "holder": learner.full_name if learner else (r.payment.payer_name or ""),
                         "method": r.payment.get_method_display()})


# --------------------------------------------------------------------------- tableau de bord / rapports
class _ReportBase(APIView):
    permission_classes = [IsAuthenticated]
    builder = None
    name = "rapport"

    def get(self, request):
        u = request.user
        if not (allowed(u, "cash_reports", "view") or allowed(u, "reports", "view")) or not cash_can(u, "view_reports"):
            raise PermissionDenied("Vous n'avez pas accès aux rapports financiers.")
        fmt = request.query_params.get("format", "json")
        if fmt != "json":
            need(u, "export", "Vous n'êtes pas autorisé à exporter les données financières.")
        report = type(self).builder(u, request.query_params)
        if fmt != "json":
            audit.log(request, "export_report", model="billing.Report", new={"report": report.title, "format": fmt})
        return cash_reports.export_response(report, fmt, f"{self.name}-{timezone.localdate():%Y%m%d}") or Response(cash_reports.report_payload(report))


class RevenueReportView(_ReportBase):
    builder = staticmethod(cash_reports.revenue_report)
    name = "recettes"


class ExpensesReportView(_ReportBase):
    builder = staticmethod(cash_reports.expenses_report)
    name = "depenses"


class CashFlowReportView(_ReportBase):
    builder = staticmethod(cash_reports.cash_flow_report)
    name = "tresorerie"


class UnpaidReportView(_ReportBase):
    builder = staticmethod(cash_reports.unpaid_report)
    name = "debiteurs"


class CashDashboardView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        u = request.user
        if not allowed(u, "payments", "view") or u.role in ("learner", "instructor") or u.role.startswith("org_"):
            raise PermissionDenied("Accès réservé à la caisse.")
        data = cash_reports.dashboard(u, request.query_params)
        sess = cash_services.open_session_for(u)
        data["my_session"] = CashSessionSerializer(sess).data if sess else None
        data["cash_perms"] = {k: cash_can(u, k) for k, _ in CASH_PERMS}
        return Response(data)


class ReminderLogViewSet(ScopedModelViewSet):
    resource = "payment_reminders"
    queryset = ReminderLog.objects.select_related("invoice", "sent_by")
    serializer_class = simple_serializer(ReminderLog, invoice_number=serializers.CharField(source="invoice.number", read_only=True),
                                         sent_by_name=serializers.SerializerMethodField(),
                                         get_sent_by_name=lambda self, r: str(r.sent_by) if r.sent_by else "")
    http_method_names = ["get", "head", "options"]
    filterset_fields = ["invoice"]
