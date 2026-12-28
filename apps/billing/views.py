import json
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.http import FileResponse, HttpResponse
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.core import audit
from apps.core.permissions import AKWABA_ADMIN, LEARNER, SCHOOL_ROLES, cash_can
from apps.core.viewsets import BaseModelSerializer, ScopedModelViewSet, make_serializer
from apps.subscriptions import providers

from . import cash_receipts, cash_reports, cash_services, services
from .models import (MOBILE_MONEY, Expense, ExpenseCategory, FinancialAccount, Installment, Invoice, InvoiceLine, Payment,
                     ReminderLog, RevenueCategory)


class InvoiceLineSerializer(serializers.ModelSerializer):
    amount = serializers.DecimalField(max_digits=14, decimal_places=0, read_only=True)

    class Meta:
        model = InvoiceLine
        fields = ["id", "description", "quantity", "unit_price", "amount"]


class InstallmentSerializer(serializers.ModelSerializer):
    status = serializers.CharField(read_only=True)
    balance = serializers.DecimalField(max_digits=12, decimal_places=0, read_only=True)

    class Meta:
        model = Installment
        fields = ["id", "invoice", "number", "amount", "due_date", "paid_amount", "balance", "status"]
        read_only_fields = ["invoice", "number", "amount", "paid_amount"]


class InvoiceSerializer(BaseModelSerializer):
    lines = InvoiceLineSerializer(many=True, required=False)
    installments = InstallmentSerializer(many=True, read_only=True)
    balance = serializers.DecimalField(max_digits=14, decimal_places=0, read_only=True)
    learner_name = serializers.CharField(source="learner.full_name", read_only=True, default=None)
    learner_matricule = serializers.CharField(source="learner.matricule", read_only=True, default=None)
    learner_phone = serializers.CharField(source="learner.phone", read_only=True, default=None)
    organization_name = serializers.CharField(source="organization.name", read_only=True, default=None)
    display_status = serializers.SerializerMethodField()
    is_overdue = serializers.SerializerMethodField()
    # Facture d'un abonnement (contenu numérique) : les applications iOS / Android ne la font pas payer
    # (règles des stores) ; les factures de formation, service rendu en agence, restent payables partout.
    is_subscription = serializers.SerializerMethodField()

    def get_is_subscription(self, inv):
        return hasattr(inv, "subscription_order")

    def get_is_overdue(self, inv):
        return cash_services.is_overdue(inv)

    def get_display_status(self, inv):
        """Brouillon / En attente de paiement / Partiellement payée / Payée / En retard / Annulée."""
        if inv.status in ("draft", "cancelled", "paid"):
            return inv.status
        if cash_services.is_overdue(inv):
            return "overdue"
        return "partial" if inv.status == "partial" else "issued"

    class Meta:
        model = Invoice
        fields = "__all__"
        read_only_fields = ["number", "paid", "parent"]

    def validate(self, attrs):
        school = self.context["request"].user.school or attrs.get("school")
        for key in ("learner", "organization", "contract", "cohort"):
            obj = attrs.get(key)
            if obj is not None and school is not None and obj.school_id != school.id:
                raise serializers.ValidationError({key: "Hors de l'auto-école."})
        if not attrs.get("learner") and not attrs.get("organization") and not self.instance:
            raise serializers.ValidationError("Un apprenant ou une organisation est requis.")
        if not attrs.get("lines") and not attrs.get("total") and not self.instance:
            raise serializers.ValidationError({"total": "Montant ou lignes requis."})
        return attrs

    def create(self, validated):
        lines = validated.pop("lines", [])
        if lines:
            validated["total"] = sum(Decimal(l["quantity"]) * l["unit_price"] for l in lines)
        with transaction.atomic():
            inv = Invoice.objects.create(**validated)
            for l in lines:
                InvoiceLine.objects.create(invoice=inv, **l)
        return inv

    def update(self, instance, validated):
        lines = validated.pop("lines", None)
        if instance.payments.filter(status="confirmed").exists() and "total" in validated:
            raise serializers.ValidationError({"total": "Facture déjà partiellement payée."})
        inst = super().update(instance, validated)
        if lines is not None:
            inst.lines.all().delete()
            for l in lines:
                InvoiceLine.objects.create(invoice=inst, **l)
            inst.total = sum(Decimal(l["quantity"]) * l["unit_price"] for l in lines)
            inst.save(update_fields=["total"])
            inst.recompute()
        return inst


class InvoiceViewSet(ScopedModelViewSet):
    resource = "invoices"
    queryset = Invoice.objects.select_related("learner", "organization").prefetch_related("lines", "installments")
    serializer_class = InvoiceSerializer
    org_lookup = "organization"
    learner_lookup = "learner__user"
    action_verbs = {"pdf": "print", "installments": "create", "convert": "create", "credit_note": "create", "pay": "view",
                    "unpaid": "view", "remind": "create", "remind_bulk": "create", "reminders": "view", "send": "print", "discount": "create"}
    filterset_fields = ["kind", "status", "learner", "organization", "contract", "cohort", "school"]
    search_fields = ["number", "title", "learner__last_name", "learner__first_name", "organization__name"]

    @action(detail=False, methods=["get"])
    def unpaid(self, request):
        """Candidats débiteurs : ?from=&to=&kind=partial|unpaid&format=json|csv|xlsx|pdf."""
        if request.user.role in (LEARNER,) or request.user.role.startswith("org_"):
            raise PermissionDenied("Réservé à l'administration.")
        report = cash_reports.unpaid_report(request.user, request.query_params)
        fmt = request.query_params.get("format", "json")
        if fmt != "json":
            if not cash_can(request.user, "export"):
                raise PermissionDenied("Vous n'êtes pas autorisé à exporter les données financières.")
            return cash_reports.export_response(report, fmt, f"debiteurs-{timezone.localdate():%Y%m%d}")
        return Response(cash_reports.report_payload(report))

    @action(detail=True, methods=["post"])
    def remind(self, request, pk=None):
        """Rappel de paiement au débiteur (in-app / SMS / WhatsApp) ; journalisé dans l'historique des relances."""
        inv = self.get_object()
        log = cash_services.send_reminder(inv, request.user, tuple(request.data.get("channels") or ("inapp", "sms")), request.data.get("message", ""))
        audit.log(request, "payment_reminder", inv, new={"channels": log.channels})
        return Response({"sent_at": log.sent_at, "channels": log.channels, "message": log.message}, status=201)

    @action(detail=False, methods=["post"], url_path="remind-bulk")
    def remind_bulk(self, request):
        """Relance groupée : {numbers: [n° de facture], channels: ["email", ...], message?}. Un message par apprenant."""
        if request.user.role in (LEARNER,) or request.user.role.startswith("org_"):
            raise PermissionDenied("Réservé à l'administration.")
        numbers = request.data.get("numbers") or []
        if not isinstance(numbers, list) or not numbers:
            raise serializers.ValidationError({"numbers": "Sélectionnez au moins une facture."})
        if len(numbers) > 500:
            raise serializers.ValidationError({"numbers": "500 factures au maximum par envoi."})
        invoices = [i for i in self.get_queryset().filter(number__in=numbers, kind=Invoice.INVOICE)
                    .exclude(status__in=["draft", "cancelled", "paid"]).select_related("learner__user", "organization", "school")
                    if i.balance > 0]
        channels = request.data.get("channels") or ["email"]
        result = cash_services.send_grouped_reminders(request.user, invoices, channels, str(request.data.get("message", ""))[:1000])
        audit.log(request, "payment_reminder_bulk", new={"learners": result["learners"], "invoices": result["invoices"],
                                                         "channels": channels})
        return Response(result, status=201)

    @action(detail=True, methods=["post"])
    def discount(self, request, pk=None):
        """Remise autorisée (droit « apply_discount ») : {amount, reason}. Journalisée avec ancien et nouveau total."""
        if not cash_can(request.user, "apply_discount"):
            raise PermissionDenied("Vous n'êtes pas autorisé à accorder une remise.")
        inv = self.get_object()
        old = {"total": str(inv.total), "discount_amount": str(inv.discount_amount)}
        try:
            amount = Decimal(str(request.data.get("amount", "0")))
        except Exception:
            raise serializers.ValidationError({"amount": "Montant invalide."})
        inv = cash_services.apply_discount(inv, request.user, amount, request.data.get("reason", ""))
        audit.log(request, "invoice_discount", inv, old=old, new={"total": str(inv.total), "discount": str(amount), "reason": inv.discount_reason})
        return Response(self.get_serializer(inv).data)

    @action(detail=True, methods=["get"])
    def reminders(self, request, pk=None):
        inv = self.get_object()
        return Response([{"sent_at": r.sent_at, "channels": r.channels, "message": r.message, "sent_by": str(r.sent_by) if r.sent_by else ""}
                         for r in inv.reminders.select_related("sent_by")])

    @action(detail=True, methods=["post"])
    def send(self, request, pk=None):
        """Envoi de la facture au candidat par e-mail (PDF joint) ou WhatsApp (message)."""
        from django.core.mail import EmailMessage
        from apps.core.messaging import send_text
        inv = self.get_object()
        channel = request.data.get("channel", "email")
        learner = inv.learner
        if channel == "email":
            to = request.data.get("to") or (learner.email if learner else "")
            if not to:
                raise serializers.ValidationError({"detail": "Aucune adresse e-mail."})
            msg = EmailMessage(f"Votre facture {inv.number}", f"Reste à payer : {int(inv.balance)} FCFA.", None, [to])
            msg.attach(f"{inv.number}.pdf", services.invoice_pdf(inv), "application/pdf")
            msg.send(fail_silently=True)
        elif channel == "whatsapp":
            to = request.data.get("to") or (learner.phone if learner else "")
            if not to:
                raise serializers.ValidationError({"detail": "Aucun numéro WhatsApp."})
            send_text("whatsapp", to, f"Facture {inv.number} : total {int(inv.total)} FCFA, reste à payer {int(inv.balance)} FCFA.")
        else:
            raise serializers.ValidationError({"channel": "email ou whatsapp."})
        audit.log(request, "send_invoice", inv, new={"channel": channel})
        return Response({"sent": True})

    @action(detail=True, methods=["get"])
    def pdf(self, request, pk=None):
        inv = self.get_object()
        resp = HttpResponse(services.invoice_pdf(inv), content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{inv.number}.pdf"'
        return resp

    @action(detail=True, methods=["post"])
    def installments(self, request, pk=None):
        inv = self.get_object()
        first = request.data.get("first_due_date") or str(timezone.localdate())
        items = services.make_installments(inv, int(request.data.get("count", 1)), date.fromisoformat(first[:10]),
                                           int(request.data.get("interval_days", 30)))
        audit.log(request, "create_installments", inv, new={"count": len(items)})
        return Response(InstallmentSerializer(items, many=True).data, status=201)

    @action(detail=True, methods=["post"])
    def convert(self, request, pk=None):
        quote = self.get_object()
        if quote.kind != Invoice.QUOTE:
            return Response({"detail": "Seul un devis peut être converti."}, status=400)
        quote.kind, quote.number, quote.status = Invoice.INVOICE, "", "issued"
        quote.issue_date = timezone.localdate()
        quote.save()
        audit.log(request, "convert_quote", quote)
        return Response(self.get_serializer(quote).data)

    @action(detail=True, methods=["post"], url_path="credit-note")
    def credit_note(self, request, pk=None):
        inv = self.get_object()
        amount = Decimal(str(request.data.get("amount", 0)))
        if inv.kind != Invoice.INVOICE or amount <= 0 or amount > inv.total:
            return Response({"detail": "Avoir invalide."}, status=400)
        with transaction.atomic():
            note = Invoice.objects.create(school=inv.school, kind=Invoice.CREDIT, learner=inv.learner,
                                          organization=inv.organization, contract=inv.contract, parent=inv,
                                          title=request.data.get("reason", "Avoir"), total=amount, status="issued",
                                          issue_date=timezone.localdate())
            inv.total -= amount
            inv.save(update_fields=["total"])
            inv.recompute()
        audit.log(request, "credit_note", note, new={"parent": inv.number, "amount": str(amount)})
        return Response(self.get_serializer(note).data, status=201)

    @action(detail=True, methods=["post"])
    def pay(self, request, pk=None):
        """Règlement Mobile Money (CinetPay) d'un MONTANT LIBRE sur cette facture : POST {"amount": <montant>}.

        Jugement (§D) : réservé à l'apprenant propriétaire de la facture, ou au personnel de l'auto-école
        (secretary/accountant/director/akwaba_admin) qui l'assiste par téléphone ; les rôles « organisation »
        (org_admin, etc.) ne sont volontairement PAS autorisés à initier ce paiement individuel à la place d'un
        apprenant. Le dépassement du solde restant est refusé (pas de sur-paiement : le plus simple et le plus sûr).
        action_verbs mappe « pay » -> « view » (vérifié ensuite ci-dessous par un contrôle de rôle explicite,
        comme le fait déjà PaymentViewSet.perform_create) car l'apprenant n'a que le verbe « view »/« print » sur
        la ressource « invoices » dans la matrice RBAC.
        """
        inv = self.get_object()
        u = request.user
        if u.role == LEARNER:
            if not inv.learner_id or inv.learner.user_id != u.id:
                raise PermissionDenied("Cette facture ne vous concerne pas.")
        elif u.role not in SCHOOL_ROLES and u.role != AKWABA_ADMIN:
            raise PermissionDenied("Paiement réservé à l'apprenant concerné ou au personnel de l'auto-école.")
        if inv.kind != Invoice.INVOICE or inv.status in ("cancelled", "draft"):
            raise serializers.ValidationError({"invoice": "Facture non payable."})
        try:
            amount = Decimal(str(request.data.get("amount", "0")))
        except Exception:
            raise serializers.ValidationError({"amount": "Montant invalide."})
        if amount <= 0 or amount > inv.balance:
            raise serializers.ValidationError({"amount": f"Montant invalide (reste à payer : {int(inv.balance)})."})
        phone = (request.data.get("phone") or (inv.learner.phone if inv.learner else "") or getattr(u, "phone", "") or "").strip()
        base_url = request.data.get("origin") or request.headers.get("Origin")
        try:
            payment, redirect_url = services.init_invoice_payment(inv, u, amount, phone, base_url)
        except providers.PaymentError as e:
            raise serializers.ValidationError({"detail": str(e)})
        audit.log(request, "invoice_pay", inv, new={"amount": str(amount), "payment": payment.pk, "method": "cinetpay"})
        return Response({"payment": PaymentSerializer(payment).data, "redirect_url": redirect_url, "mock": providers.is_mock()}, status=201)


class InstallmentDetailSerializer(InstallmentSerializer):
    """Échéance avec le contexte facture, candidat et paiements, pour la page « Échéances »."""
    invoice_number = serializers.CharField(source="invoice.number", read_only=True)
    invoice_title = serializers.CharField(source="invoice.title", read_only=True)
    invoice_total = serializers.DecimalField(source="invoice.total", max_digits=14, decimal_places=0, read_only=True)
    invoice_paid = serializers.DecimalField(source="invoice.paid", max_digits=14, decimal_places=0, read_only=True)
    invoice_balance = serializers.DecimalField(source="invoice.balance", max_digits=14, decimal_places=0, read_only=True)
    invoice_status = serializers.CharField(source="invoice.status", read_only=True)
    installments_count = serializers.SerializerMethodField()
    learner = serializers.IntegerField(source="invoice.learner_id", read_only=True)
    learner_last_name = serializers.CharField(source="invoice.learner.last_name", read_only=True, default=None)
    learner_first_name = serializers.CharField(source="invoice.learner.first_name", read_only=True, default=None)
    learner_matricule = serializers.CharField(source="invoice.learner.matricule", read_only=True, default=None)
    learner_email = serializers.CharField(source="invoice.learner.email", read_only=True, default=None)
    learner_phone = serializers.CharField(source="invoice.learner.phone", read_only=True, default=None)
    organization_name = serializers.CharField(source="invoice.organization.name", read_only=True, default=None)
    payments_count = serializers.SerializerMethodField()
    last_payment = serializers.SerializerMethodField()

    class Meta(InstallmentSerializer.Meta):
        fields = InstallmentSerializer.Meta.fields + [
            "invoice_number", "invoice_title", "invoice_total", "invoice_paid", "invoice_balance", "invoice_status", "installments_count",
            "learner", "learner_last_name", "learner_first_name", "learner_matricule", "learner_email", "learner_phone", "organization_name",
            "payments_count", "last_payment"]

    def _confirmed(self, i):
        return [p for p in i.invoice.payments.all() if p.status in Payment.COUNTED]   # prefetch : pas de requête par ligne

    def get_installments_count(self, i):
        return len(i.invoice.installments.all())

    def get_payments_count(self, i):
        return len(self._confirmed(i))

    def get_last_payment(self, i):
        ps = sorted(self._confirmed(i), key=lambda p: p.paid_at or p.created_at, reverse=True)
        p = ps[0] if ps else None
        return {"id": p.pk, "date": p.paid_at or p.created_at, "amount": int(p.amount), "method": p.get_method_display(),
                "reference": p.txn_ref or p.receipt_number, "receipt_number": p.receipt_number} if p else None


class InstallmentViewSet(ScopedModelViewSet):
    resource = "installments"
    queryset = Installment.objects.select_related("invoice", "invoice__learner", "invoice__organization").prefetch_related(
        "invoice__payments", "invoice__installments")
    serializer_class = InstallmentDetailSerializer
    search_fields = ["invoice__number", "invoice__title", "invoice__learner__last_name", "invoice__learner__first_name",
                     "invoice__learner__matricule", "invoice__learner__email", "invoice__learner__phone", "invoice__organization__name"]
    school_lookup = "invoice__school"
    org_lookup = "invoice__organization"
    learner_lookup = "invoice__learner__user"
    http_method_names = ["get", "patch", "head", "options"]
    filterset_fields = ["invoice"]

    def get_queryset(self):
        qs = super().get_queryset()
        st = self.request.query_params.get("status")
        today = timezone.localdate()
        from django.db.models import F
        if st == "late":
            qs = qs.filter(due_date__lt=today, paid_amount__lt=F("amount"))
        elif st == "paid":
            qs = qs.filter(paid_amount__gte=F("amount"))
        elif st == "due":
            qs = qs.filter(due_date=today, paid_amount__lt=F("amount"))
        return qs


class PaymentSerializer(BaseModelSerializer):
    invoice_number = serializers.CharField(source="invoice.number", read_only=True)
    has_receipt_file = serializers.SerializerMethodField()
    learner = serializers.IntegerField(source="invoice.learner_id", read_only=True)
    learner_name = serializers.CharField(source="invoice.learner.full_name", read_only=True, default=None)
    learner_matricule = serializers.CharField(source="invoice.learner.matricule", read_only=True, default=None)
    learner_phone = serializers.CharField(source="invoice.learner.phone", read_only=True, default=None)
    learner_first_name = serializers.CharField(source="invoice.learner.first_name", read_only=True, default=None)
    learner_last_name = serializers.CharField(source="invoice.learner.last_name", read_only=True, default=None)
    learner_email = serializers.CharField(source="invoice.learner.email", read_only=True, default=None)
    organization_name = serializers.CharField(source="invoice.organization.name", read_only=True, default=None)
    contact_phone = serializers.SerializerMethodField()
    invoice_balance = serializers.DecimalField(source="invoice.balance", max_digits=14, decimal_places=0, read_only=True)
    category_label = serializers.CharField(source="category.label", read_only=True, default=None)
    cashier_name = serializers.SerializerMethodField()
    receipt_id = serializers.SerializerMethodField()
    account_label = serializers.CharField(source="account.label", read_only=True, default=None)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    method_label = serializers.CharField(source="get_method_display", read_only=True)

    def get_has_receipt_file(self, p):
        return bool(p.receipt_file)

    def get_contact_phone(self, p):
        l = p.invoice.learner
        return (l.phone if l and l.phone else "") or p.payer_phone

    def get_cashier_name(self, p):
        u = p.recorded_by
        return (f"{u.first_name} {u.last_name}".strip() or u.email) if u else ""

    def get_receipt_id(self, p):
        r = p.receipts.filter(status="valid").first()
        return r.pk if r else None

    class Meta:
        model = Payment
        fields = "__all__"
        extra_kwargs = {"receipt_file": {"write_only": True}}
        read_only_fields = ["status", "provider_ref", "receipt_number", "paid_at", "raw_payload", "recorded_by", "txn_ref", "fee",
                            "net_amount", "refunded_amount", "cancelled_at", "cancelled_by", "cancel_reason", "session"]


class PaymentViewSet(ScopedModelViewSet):
    resource = "payments"
    queryset = Payment.objects.select_related("invoice")
    serializer_class = PaymentSerializer
    org_lookup = "invoice__organization"
    learner_lookup = "invoice__learner__user"
    http_method_names = ["get", "post", "head", "options"]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    action_verbs = {"receipt": "print", "sandbox_confirm": "create", "proof": "view", "attach_proof": "create", "verify": "view",
                    "cancel": "create", "refund": "create", "confirm_external": "create", "reject_external": "create",
                    "initiate": "create"}
    filterset_fields = ["status", "method", "invoice", "school", "category", "recorded_by", "session", "is_external"]
    search_fields = ["provider_ref", "reference", "receipt_number", "txn_ref", "invoice__number", "payer_phone", "payer_name",
                     "invoice__learner__last_name", "invoice__learner__first_name", "invoice__learner__matricule", "invoice__learner__phone",
                     "invoice__learner__email"]

    def get_queryset(self):
        qs = super().get_queryset().select_related("invoice__learner", "invoice__organization", "category", "recorded_by", "account")
        p = self.request.query_params
        if p.get("from"):
            qs = qs.filter(created_at__date__gte=p["from"])
        if p.get("to"):
            qs = qs.filter(created_at__date__lte=p["to"])
        if p.get("learner"):
            qs = qs.filter(invoice__learner_id=p["learner"])
        u = self.request.user
        if u.role == "cashier" and not cash_can(u, "view_others"):
            qs = qs.filter(recorded_by=u)   # un caissier ne voit que ses propres encaissements
        return qs

    def _check_reference(self, school, method, reference, exclude=None):
        if cash_services.duplicate_reference(school, method, reference, exclude):
            audit.log(self.request, "duplicate_payment_reference", model="billing.Payment", new={"method": method, "reference": reference}, school_id=school.pk)
            cash_services.notify_roles(school.pk, "momo_suspect", "Référence de paiement déjà utilisée", f"{method} : {reference}")
            raise serializers.ValidationError({"reference": "Cette référence de transaction a déjà été enregistrée."})

    def perform_create(self, serializer):
        u = self.request.user
        inv = serializer.validated_data["invoice"]
        if u.role != AKWABA_ADMIN and inv.school_id != u.school_id:
            raise serializers.ValidationError({"invoice": "Facture inaccessible."})
        if u.role == LEARNER and (not inv.learner or inv.learner.user_id != u.id):
            raise PermissionDenied("Cette facture ne vous concerne pas.")
        if u.role != LEARNER and not cash_can(u, "create_payment"):
            raise PermissionDenied("Vous n'êtes pas autorisé à créer un encaissement.")
        if inv.kind != Invoice.INVOICE or inv.status in ("cancelled", "draft"):
            raise serializers.ValidationError({"invoice": "Facture non payable."})
        amount = serializer.validated_data["amount"]
        if amount <= 0 or amount > inv.balance:
            raise serializers.ValidationError({"amount": f"Montant invalide (reste à payer : {int(inv.balance)})."})
        method = serializer.validated_data["method"]
        is_online = method in MOBILE_MONEY or method == "card"
        external = bool(serializer.validated_data.get("is_external")) and method in MOBILE_MONEY
        if u.role == LEARNER and not is_online:
            raise PermissionDenied("Les apprenants paient en ligne (Mobile Money / carte).")
        if u.role == LEARNER and external:
            raise PermissionDenied("Réservé au personnel de l'auto-école.")
        self._check_reference(inv.school, method, serializer.validated_data.get("reference", ""))
        acct = serializer.validated_data.get("account")
        if acct is not None and acct.school_id != inv.school_id:
            raise serializers.ValidationError({"account": "Compte inaccessible."})
        f = serializer.validated_data.get("receipt_file")
        if f is not None and (f.size > 10 * 1024 * 1024 or not f.name.lower().endswith((".pdf", ".png", ".jpg", ".jpeg"))):
            raise serializers.ValidationError({"receipt_file": "PDF, PNG ou JPG de 10 Mo maximum."})
        session = None
        if method == "cash":
            if cash_services.registers_required(inv.school):
                # le reçu est émis par le système : le justificatif signé n'est plus exigé, mais une caisse ouverte l'est
                session = cash_services.open_session_for(u, inv.school)
                if session is None:
                    raise serializers.ValidationError({"detail": "Ouvrez votre caisse avant d'enregistrer un encaissement en espèces."})
            elif not f:
                raise serializers.ValidationError({"receipt_file": "Joignez le reçu signé du paiement en espèces (PDF ou photo)."})
        if external:
            if not serializer.validated_data.get("reference"):
                raise serializers.ValidationError({"reference": "La référence de la transaction Mobile Money est obligatoire."})
            # jamais confirmé automatiquement : en attente de vérification de la réception effective (§5.3)
            payment = serializer.save(school=inv.school, status="pending", recorded_by=u, is_external=True)
        elif is_online:
            # jamais confirmé ici : uniquement via le webhook du fournisseur
            payment = serializer.save(school=inv.school, status="pending", provider_ref=services.new_provider_ref(method),
                                      recorded_by=u)
        else:
            payment = serializer.save(school=inv.school, status="pending", recorded_by=u, session=session)
            services.confirm_payment(payment, actor=u)
            payment.refresh_from_db()
        audit.log(self.request, "create", payment, new={"amount": str(payment.amount), "method": payment.method,
                                                        "status": payment.status, "txn_ref": payment.txn_ref})
        self.created = payment

    def update(self, request, *args, **kwargs):
        raise PermissionDenied("Un encaissement ne se modifie pas : annulez-le puis ressaisissez-le (historique conservé).")

    @action(detail=False, methods=["post"], url_path="mobile-money/initiate")
    def initiate(self, request):
        """Mode A : demande de paiement Mobile Money intégré. Le paiement reste « en cours de traitement » tant que le
        prestataire n'a pas confirmé (webhook authentifié ou re-vérification serveur) — jamais sur simple déclaration."""
        u = request.user
        if not cash_can(u, "create_payment"):
            raise PermissionDenied("Vous n'êtes pas autorisé à créer un encaissement.")
        inv = Invoice.objects.filter(pk=request.data.get("invoice")).first()
        if inv is None or (u.role != AKWABA_ADMIN and inv.school_id != u.school_id):
            raise serializers.ValidationError({"invoice": "Facture inaccessible."})
        method = request.data.get("method")
        if method not in MOBILE_MONEY:
            raise serializers.ValidationError({"method": "Opérateur Mobile Money requis (orange_money, mtn_momo, moov_money, wave)."})
        try:
            amount = Decimal(str(request.data.get("amount", "0")))
        except Exception:
            raise serializers.ValidationError({"amount": "Montant invalide."})
        if amount <= 0 or amount > inv.balance or inv.kind != Invoice.INVOICE or inv.status in ("cancelled", "draft"):
            raise serializers.ValidationError({"amount": f"Montant invalide (reste à payer : {int(inv.balance)})."})
        phone = (request.data.get("phone") or (inv.learner.phone if inv.learner else "")).strip()
        if not phone:
            raise serializers.ValidationError({"phone": "Numéro du payeur requis."})
        cat = RevenueCategory.objects.filter(pk=request.data.get("category"), school=inv.school).first() if request.data.get("category") else None
        payment = Payment.objects.create(school=inv.school, invoice=inv, method=method, amount=amount, status="processing", payer_phone=phone,
                                         provider_ref=services.new_provider_ref(method), recorded_by=u, category=cat,
                                         observation=(request.data.get("observation") or "")[:255])
        audit.log(request, "initiate_mobile_money", payment, new={"amount": str(amount), "method": method, "txn_ref": payment.txn_ref})
        return Response(self.get_serializer(payment).data, status=201)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        """Annulation avec motif (écriture inverse + reçu annulé). Jamais de suppression."""
        if not cash_can(request.user, "cancel_payment"):
            raise PermissionDenied("Vous n'êtes pas autorisé à annuler un encaissement.")
        p = self.get_object()
        old = {"status": p.status}
        p = cash_services.cancel_payment(p, request.user, request.data.get("reason", ""))
        audit.log(request, "cancel_payment", p, old=old, new={"status": p.status, "reason": p.cancel_reason})
        return Response(self.get_serializer(p).data)

    @action(detail=True, methods=["post"])
    def refund(self, request, pk=None):
        """Demande de remboursement rattachée à ce paiement (RG15) — à valider via /cash/refunds/{id}/approve/."""
        if not cash_can(request.user, "refund"):
            raise PermissionDenied("Vous n'êtes pas autorisé à demander un remboursement.")
        p = self.get_object()
        account = FinancialAccount.objects.filter(pk=request.data.get("account"), school=p.school).first() if request.data.get("account") else None
        r = cash_services.request_refund(p, request.user, request.data.get("amount", 0), request.data.get("reason", ""),
                                         request.data.get("method", "cash"), account)
        audit.log(request, "request_refund", r, new={"amount": str(r.amount), "payment": p.txn_ref, "reason": r.reason})
        return Response({"refund": r.pk, "reference": r.reference, "status": r.status}, status=201)

    @action(detail=True, methods=["post"], url_path="confirm-external")
    def confirm_external(self, request, pk=None):
        """Mode B : la réception effective du transfert a été vérifiée (relevé de l'opérateur) -> confirmation."""
        if not cash_can(request.user, "validate_ops"):
            raise PermissionDenied("Vérification réservée aux responsables habilités.")
        p = self.get_object()
        if not p.is_external or p.status != "pending":
            raise serializers.ValidationError({"detail": "Seul un paiement Mobile Money externe en attente peut être vérifié."})
        self._check_reference(p.school, p.method, p.reference, exclude=p)
        p = services.confirm_payment(p, {"verified_by": request.user.pk, "note": request.data.get("note", "")}, actor=request.user)
        audit.log(request, "confirm_external_payment", p, new={"txn_ref": p.txn_ref, "note": request.data.get("note", "")})
        return Response(self.get_serializer(p).data)

    @action(detail=True, methods=["post"], url_path="reject-external")
    def reject_external(self, request, pk=None):
        if not cash_can(request.user, "validate_ops"):
            raise PermissionDenied("Vérification réservée aux responsables habilités.")
        p = self.get_object()
        if not p.is_external or p.status != "pending":
            raise serializers.ValidationError({"detail": "Seul un paiement Mobile Money externe en attente peut être rejeté."})
        if not request.data.get("reason"):
            raise serializers.ValidationError({"reason": "Le motif du rejet est obligatoire."})
        p.status, p.cancel_reason = "rejected", request.data["reason"][:255]
        p.save(update_fields=["status", "cancel_reason", "updated_at"])
        if p.recorded_by:
            from apps.core.notify import notify
            notify(p.recorded_by, "payment_failed", "Paiement Mobile Money rejeté", f"{p.txn_ref} : {p.cancel_reason}")
        audit.log(request, "reject_external_payment", p, new={"reason": p.cancel_reason})
        return Response(self.get_serializer(p).data)

    @action(detail=True, methods=["get"])
    def proof(self, request, pk=None):
        """Reçu / justificatif téléversé par la secrétaire (téléchargement authentifié et tracé)."""
        p = self.get_object()
        if not p.receipt_file:
            return Response({"detail": "Aucun justificatif."}, status=404)
        audit.log(request, "download_payment_proof", p)
        return FileResponse(p.receipt_file.open("rb"), as_attachment=True, filename=p.receipt_file.name.split("/")[-1])

    @action(detail=True, methods=["post"], url_path="attach-proof")
    def attach_proof(self, request, pk=None):
        """Ajoute (ou remplace) le reçu d'un paiement déjà enregistré."""
        p = self.get_object()
        if request.user.role == LEARNER:
            raise PermissionDenied("Réservé au secrétariat.")
        f = request.FILES.get("file")
        if f is None or f.size > 10 * 1024 * 1024 or not f.name.lower().endswith((".pdf", ".png", ".jpg", ".jpeg")):
            return Response({"file": "PDF, PNG ou JPG de 10 Mo maximum."}, status=400)
        p.receipt_file = f
        p.save(update_fields=["receipt_file", "updated_at"])
        audit.log(request, "attach_payment_proof", p)
        return Response(self.get_serializer(p).data)

    @action(detail=True, methods=["get"])
    def receipt(self, request, pk=None):
        p = self.get_object()
        if p.status not in Payment.COUNTED:
            return Response({"detail": "Paiement non confirmé."}, status=400)
        r = cash_services.issue_receipt(p, request.user)
        duplicata = r.print_count > 0 or request.query_params.get("duplicata") in ("1", "true")
        r.print_count += 1
        r.save(update_fields=["print_count", "updated_at"])
        resp = HttpResponse(cash_receipts.receipt_pdf(r, duplicata), content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{r.number}.pdf"'
        return resp

    @action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        """Retour de la page de paiement CinetPay (règlement direct de facture, §D) : re-vérification serveur du
        statut auprès de CinetPay, jamais sur la foi du navigateur (même principe que OrderViewSet.verify)."""
        p = self.get_object()
        try:
            p = services.finalize_payment(p)
        except providers.PaymentError as e:
            return Response({"detail": str(e)}, status=502)
        return Response(self.get_serializer(p).data)

    @action(detail=True, methods=["post"], url_path="sandbox-confirm")
    def sandbox_confirm(self, request, pk=None):
        """Simulateur de fournisseur (DEBUG uniquement) : émet un événement signé vers le même traitement que le webhook."""
        if not settings.DEBUG:
            return Response({"detail": "Indisponible."}, status=404)
        p = self.get_object()
        ok = request.data.get("success", True) not in (False, "false", "0")
        data = {"provider_ref": p.provider_ref, "status": "success" if ok else "failed", "amount": str(int(p.amount))}
        _, outcome = services.process_provider_event(data)
        audit.log(request, "sandbox_provider_event", p, new={"outcome": outcome})
        p.refresh_from_db()
        return Response(self.get_serializer(p).data)


class PaymentWebhookView(APIView):
    """Webhook fournisseur Mobile Money. Authentifié par signature HMAC-SHA256 (en-tête X-Signature)."""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "webhook"

    def post(self, request):
        body = request.body
        if not services.verify_signature(body, request.headers.get("X-Signature", "")):
            audit.log(request, "webhook_rejected", model="billing.Payment")
            return Response({"detail": "Signature invalide."}, status=401)
        try:
            data = json.loads(body)
        except ValueError:
            return Response({"detail": "JSON invalide."}, status=400)
        payment, outcome = services.process_provider_event(data)
        audit.log(request, "webhook_" + outcome, payment, new=data, model="billing.Payment")
        if outcome == "unknown":
            return Response({"detail": "Paiement inconnu."}, status=404)
        if outcome == "amount_mismatch":
            return Response({"detail": "Montant incohérent."}, status=422)
        return Response({"result": outcome})


payment_webhook = PaymentWebhookView.as_view()


class ExpenseSerializer(BaseModelSerializer):
    category_label = serializers.SerializerMethodField()
    requester_name = serializers.SerializerMethodField()
    validator_name = serializers.SerializerMethodField()
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    account_label = serializers.CharField(source="account.label", read_only=True, default=None)

    def get_category_label(self, e):
        return e.expense_category.label if e.expense_category else e.get_category_display()

    def get_requester_name(self, e):
        return str(e.requester) if e.requester else ""

    def get_validator_name(self, e):
        return str(e.validator) if e.validator else ""

    class Meta:
        model = Expense
        fields = "__all__"
        read_only_fields = ["status", "reference", "requester", "validator", "validated_at", "reject_reason"]


class ExpenseViewSet(ScopedModelViewSet):
    """Dépenses : brouillon -> soumise -> approuvée/rejetée -> décaissée (mouvement de caisse). Aucune suppression
    d'une dépense soumise ou décaissée."""
    resource = "expenses"
    queryset = Expense.objects.select_related("expense_category", "requester", "validator", "account")
    serializer_class = ExpenseSerializer
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    action_verbs = {"submit": "create", "approve": "create", "reject": "create", "pay": "create"}
    filterset_fields = ["category", "expense_category", "agency", "vehicle", "instructor", "school", "status", "method"]
    search_fields = ["description", "label", "reference", "payee"]
    ordering_fields = ["date", "amount"]

    def before_create(self, serializer, kwargs):
        kwargs["status"] = "draft"
        kwargs["requester"] = self.request.user

    def perform_update(self, serializer):
        if serializer.instance.status not in ("draft", "rejected") and not (
                serializer.instance.status == "paid" and not serializer.instance.movements.exists()):
            raise PermissionDenied("Une dépense soumise ou décaissée ne peut plus être modifiée.")
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        if instance.status != "draft":
            raise PermissionDenied("Seul un brouillon de dépense peut être supprimé.")
        super().perform_destroy(instance)

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        e = cash_services.submit_expense(self.get_object(), request.user)
        audit.log(request, "submit_expense", e, new={"status": e.status})
        return Response(self.get_serializer(e).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        if not cash_can(request.user, "validate_expense"):
            raise PermissionDenied("Vous n'êtes pas autorisé à valider une dépense.")
        e = cash_services.approve_expense(self.get_object(), request.user)
        audit.log(request, "approve_expense", e)
        return Response(self.get_serializer(e).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        if not cash_can(request.user, "validate_expense"):
            raise PermissionDenied("Vous n'êtes pas autorisé à valider une dépense.")
        e = cash_services.reject_expense(self.get_object(), request.user, request.data.get("reason", ""))
        audit.log(request, "reject_expense", e, new={"reason": e.reject_reason})
        return Response(self.get_serializer(e).data)

    @action(detail=True, methods=["post"])
    def pay(self, request, pk=None):
        if not cash_can(request.user, "validate_expense"):
            raise PermissionDenied("Le décaissement est réservé aux personnes habilitées à valider les dépenses.")
        account = FinancialAccount.objects.filter(pk=request.data.get("account")).first() if request.data.get("account") else None
        e = cash_services.pay_expense(self.get_object(), request.user, account)
        audit.log(request, "pay_expense", e, new={"account": str(e.account), "amount": str(e.amount)})
        return Response(self.get_serializer(e).data)
