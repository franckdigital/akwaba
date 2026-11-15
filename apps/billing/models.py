from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from apps.core.models import TimeStamped


class Invoice(TimeStamped):
    QUOTE, INVOICE, CREDIT = "quote", "invoice", "credit_note"
    KINDS = [(QUOTE, "Devis"), (INVOICE, "Facture"), (CREDIT, "Avoir")]
    STATUS = [("draft", "Brouillon"), ("issued", "Émise"), ("partial", "Partiellement payée"), ("paid", "Payée"),
              ("cancelled", "Annulée")]
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="invoices")
    kind = models.CharField(max_length=12, choices=KINDS, default=INVOICE)
    number = models.CharField(max_length=40, blank=True)
    learner = models.ForeignKey("learners.Learner", null=True, blank=True, on_delete=models.SET_NULL, related_name="invoices")
    organization = models.ForeignKey("organizations.Organization", null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="invoices")
    contract = models.ForeignKey("organizations.Contract", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="invoices")
    cohort = models.ForeignKey("organizations.Cohort", null=True, blank=True, on_delete=models.SET_NULL, related_name="invoices")
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="credit_notes")
    title = models.CharField(max_length=255, blank=True)
    total = models.DecimalField(max_digits=14, decimal_places=0, default=0)
    paid = models.DecimalField(max_digits=14, decimal_places=0, default=0)
    status = models.CharField(max_length=12, choices=STATUS, default="issued")
    issue_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    discount_amount = models.DecimalField("Remises accordées (cumul)", max_digits=14, decimal_places=0, default=0)
    discount_reason = models.CharField(max_length=255, blank=True)
    discount_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.number or f"Facture #{self.pk}"

    @property
    def balance(self):
        return self.total - self.paid

    def save(self, *args, **kwargs):
        new = self.pk is None
        super().save(*args, **kwargs)
        if not self.number:
            prefix = {"quote": "DEV", "invoice": "FAC", "credit_note": "AV"}[self.kind]
            self.number = f"{prefix}-{self.school_id}-{self.created_at:%Y}-{self.pk:06d}"
            super().save(update_fields=["number"])

    def recompute(self):
        """Recalcule le montant payé / statut à partir des paiements confirmés."""
        if self.kind == self.QUOTE or self.status in ("cancelled", "draft"):
            return
        # Recette nette : paiements confirmés (ou partiellement/totalement remboursés) moins ce qui a été remboursé.
        self.paid = sum((p.amount - p.refunded_amount for p in self.payments.filter(status__in=Payment.COUNTED)), Decimal(0))
        if self.paid <= 0:
            self.status = "issued"
        elif self.paid >= self.total:
            self.status = "paid"
        else:
            self.status = "partial"
        self.save(update_fields=["paid", "status", "updated_at"])


class InvoiceLine(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    description = models.CharField(max_length=255)
    quantity = models.DecimalField(max_digits=8, decimal_places=2, default=1)
    unit_price = models.DecimalField(max_digits=12, decimal_places=0, default=0)

    @property
    def amount(self):
        return self.quantity * self.unit_price


class Installment(TimeStamped):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="installments")
    number = models.PositiveSmallIntegerField()
    amount = models.DecimalField(max_digits=12, decimal_places=0)
    due_date = models.DateField()
    paid_amount = models.DecimalField(max_digits=12, decimal_places=0, default=0)

    class Meta:
        ordering = ["invoice", "number"]

    @property
    def balance(self):
        return self.amount - self.paid_amount

    @property
    def status(self):
        from django.utils import timezone
        today = timezone.localdate()
        if self.paid_amount >= self.amount:
            return "paid"
        if self.due_date < today:
            return "late"
        if self.paid_amount > 0:
            return "partial"
        if self.due_date == today:
            return "due"
        return "upcoming"


PAYMENT_METHODS = [("orange_money", "Orange Money"), ("mtn_momo", "MTN MoMo"), ("moov_money", "Moov Money"),
                   ("wave", "Wave"), ("cinetpay", "CinetPay (Mobile Money / Carte)"), ("cash", "Espèces"), ("transfer", "Virement"), ("card", "Carte bancaire"),
                   ("other", "Autre")]
MOBILE_MONEY = {"orange_money", "mtn_momo", "moov_money", "wave"}


class Payment(TimeStamped):
    STATUS = [("pending", "En attente"), ("processing", "En cours de traitement"), ("confirmed", "Confirmé"),
              ("rejected", "Rejeté"), ("failed", "Échoué"), ("cancelled", "Annulé"), ("refunded", "Remboursé"),
              ("partially_refunded", "Partiellement remboursé")]
    COUNTED = ("confirmed", "partially_refunded", "refunded")   # statuts comptabilisés comme recette encaissée (RG05)
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="payments")
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="payments")
    method = models.CharField(max_length=15, choices=PAYMENT_METHODS)
    amount = models.DecimalField(max_digits=12, decimal_places=0)
    status = models.CharField(max_length=20, choices=STATUS, default="pending")
    payer_phone = models.CharField(max_length=30, blank=True)
    provider_ref = models.CharField(max_length=100, blank=True, db_index=True)
    reference = models.CharField(max_length=100, blank=True)
    receipt_number = models.CharField(max_length=40, blank=True)
    receipt_file = models.FileField("Reçu / justificatif signé", upload_to="payments/receipts/", null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    raw_payload = models.JSONField(null=True, blank=True)
    recorded_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    # --- module de caisse
    txn_ref = models.CharField("Référence transaction", max_length=30, unique=True, null=True, blank=True, editable=False)
    category = models.ForeignKey("RevenueCategory", null=True, blank=True, on_delete=models.SET_NULL, related_name="payments")
    session = models.ForeignKey("CashSession", null=True, blank=True, on_delete=models.PROTECT, related_name="payments")
    account = models.ForeignKey("FinancialAccount", null=True, blank=True, on_delete=models.PROTECT, related_name="payments")
    payer_name = models.CharField("Nom du payeur", max_length=150, blank=True)
    beneficiary_phone = models.CharField("N° bénéficiaire (Mobile Money)", max_length=30, blank=True)
    is_external = models.BooleanField("Mobile Money externe (saisi manuellement)", default=False)
    external_paid_at = models.DateTimeField("Date/heure du transfert externe", null=True, blank=True)
    fee = models.DecimalField("Frais de transaction", max_digits=12, decimal_places=0, default=0)
    net_amount = models.DecimalField("Montant net reçu", max_digits=12, decimal_places=0, null=True, blank=True)
    observation = models.CharField(max_length=255, blank=True)
    refunded_amount = models.DecimalField(max_digits=12, decimal_places=0, default=0)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    cancel_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if not self.txn_ref:
            self.txn_ref = f"TRX-{self.created_at:%y%m%d}-{self.pk:06d}"
            Payment.objects.filter(pk=self.pk).update(txn_ref=self.txn_ref)

    @property
    def refundable(self):
        return self.amount - self.refunded_amount if self.status in self.COUNTED else Decimal(0)


class Expense(TimeStamped):
    CATEGORIES = [("salary", "Salaires"), ("commission", "Commissions"), ("fuel", "Carburant"),
                  ("maintenance", "Maintenance"), ("rent", "Loyers"), ("supplies", "Fournitures"),
                  ("communication", "Communication"), ("other", "Autres charges")]
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="expenses")
    agency = models.ForeignKey("schools.Agency", null=True, blank=True, on_delete=models.SET_NULL, related_name="expenses")
    category = models.CharField(max_length=15, choices=CATEGORIES, blank=True, default="other")
    amount = models.DecimalField(max_digits=12, decimal_places=0)
    date = models.DateField()
    description = models.CharField(max_length=255, blank=True)
    vehicle = models.ForeignKey("practice.Vehicle", null=True, blank=True, on_delete=models.SET_NULL, related_name="expenses")
    instructor = models.ForeignKey("practice.Instructor", null=True, blank=True, on_delete=models.SET_NULL, related_name="expenses")
    # --- circuit de validation (module de caisse). Les dépenses historiques restent « paid » (aucun mouvement de caisse).
    STATUS = [("draft", "Brouillon"), ("submitted", "Soumise"), ("approved", "Approuvée"), ("rejected", "Rejetée"),
              ("paid", "Décaissée")]
    reference = models.CharField(max_length=30, unique=True, null=True, blank=True, editable=False)
    label = models.CharField("Libellé", max_length=255, blank=True)
    expense_category = models.ForeignKey("ExpenseCategory", null=True, blank=True, on_delete=models.SET_NULL, related_name="expenses")
    payee = models.CharField("Bénéficiaire", max_length=150, blank=True)
    method = models.CharField("Mode de règlement", max_length=15, choices=PAYMENT_METHODS, blank=True)
    account = models.ForeignKey("FinancialAccount", null=True, blank=True, on_delete=models.PROTECT, related_name="expenses")
    proof = models.FileField("Justificatif", upload_to="expenses/proofs/", null=True, blank=True)
    requester = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    validator = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    validated_at = models.DateTimeField(null=True, blank=True)
    observation = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=10, choices=STATUS, default="paid")
    reject_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-date"]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if not self.reference:
            self.reference = f"DEP-{self.date:%y%m}-{self.pk:06d}"
            Expense.objects.filter(pk=self.pk).update(reference=self.reference)


# =============================================================================== MODULE DE CAISSE
class FinancialAccount(TimeStamped):
    """Compte détenant des fonds : caisse physique, compte Mobile Money ou banque (soldes et journaux distincts)."""
    KINDS = [("cash", "Espèces (caisse)"), ("mobile_money", "Mobile Money"), ("bank", "Banque")]
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="financial_accounts")
    label = models.CharField("Libellé", max_length=120)
    kind = models.CharField("Type", max_length=15, choices=KINDS)
    operator = models.CharField("Opérateur", max_length=15, blank=True, choices=[(k, v) for k, v in PAYMENT_METHODS if k in MOBILE_MONEY])
    identifier = models.CharField("Numéro / identifiant", max_length=60, blank=True)
    holder = models.CharField("Titulaire", max_length=150, blank=True)
    opening_balance = models.DecimalField("Solde d'ouverture", max_digits=14, decimal_places=0, default=0)
    is_active = models.BooleanField("Actif", default=True)

    class Meta:
        ordering = ["kind", "label"]

    def __str__(self):
        return self.label

    @property
    def balance(self):
        agg = self.movements.aggregate(i=models.Sum("amount", filter=models.Q(direction="in")),
                                       o=models.Sum("amount", filter=models.Q(direction="out")))
        return self.opening_balance + (agg["i"] or 0) - (agg["o"] or 0)


class CashRegister(TimeStamped):
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="cash_registers")
    agency = models.ForeignKey("schools.Agency", null=True, blank=True, on_delete=models.SET_NULL, related_name="cash_registers")
    name = models.CharField("Caisse", max_length=120)
    account = models.OneToOneField(FinancialAccount, on_delete=models.PROTECT, related_name="register")
    is_active = models.BooleanField("Active", default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class CashSession(TimeStamped):
    """Ouverture / clôture d'une caisse par un caissier (une session ouverte à la fois par caisse et par caissier)."""
    STATUS = [("open", "Ouverte"), ("closed", "Clôturée"), ("validated", "Validée"), ("rejected", "Rejetée")]
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="cash_sessions")
    register = models.ForeignKey(CashRegister, on_delete=models.PROTECT, related_name="sessions")
    cashier = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="cash_sessions")
    opened_at = models.DateTimeField(default=timezone.now)
    opening_amount = models.DecimalField("Fonds initial", max_digits=14, decimal_places=0, default=0)
    opening_comment = models.CharField(max_length=255, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    expected_amount = models.DecimalField("Solde théorique", max_digits=14, decimal_places=0, null=True, blank=True)
    counted_amount = models.DecimalField("Montant compté", max_digits=14, decimal_places=0, null=True, blank=True)
    gap = models.DecimalField("Écart", max_digits=14, decimal_places=0, null=True, blank=True)
    gap_justification = models.CharField(max_length=500, blank=True)
    close_comment = models.CharField(max_length=255, blank=True)
    totals = models.JSONField(default=dict, blank=True)   # détail figé à la clôture (RG08)
    status = models.CharField(max_length=10, choices=STATUS, default="open")
    reviewed_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_comment = models.CharField(max_length=500, blank=True)
    reopen_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["-opened_at"]

    def __str__(self):
        return f"Session {self.register} — {self.cashier} — {self.opened_at:%d/%m/%Y}"


class CashMovement(models.Model):
    """Journal des mouvements d'un compte. Immuable : une correction passe par un mouvement inverse (RG06)."""
    DIRECTIONS = [("in", "Entrée"), ("out", "Sortie")]
    REASONS = [("opening", "Fonds initial"), ("payment", "Encaissement"), ("expense", "Dépense"), ("refund", "Remboursement"),
               ("transfer", "Transfert interne"), ("correction", "Correction / annulation")]
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="cash_movements")
    reference = models.CharField(max_length=30, unique=True, editable=False, blank=True, null=True)
    account = models.ForeignKey(FinancialAccount, on_delete=models.PROTECT, related_name="movements")
    session = models.ForeignKey(CashSession, null=True, blank=True, on_delete=models.PROTECT, related_name="movements")
    direction = models.CharField(max_length=3, choices=DIRECTIONS)
    reason = models.CharField(max_length=12, choices=REASONS)
    amount = models.DecimalField(max_digits=14, decimal_places=0)
    payment = models.ForeignKey(Payment, null=True, blank=True, on_delete=models.PROTECT, related_name="movements")
    expense = models.ForeignKey(Expense, null=True, blank=True, on_delete=models.PROTECT, related_name="movements")
    refund = models.ForeignKey("Refund", null=True, blank=True, on_delete=models.PROTECT, related_name="movements")
    transfer = models.ForeignKey("Transfer", null=True, blank=True, on_delete=models.PROTECT, related_name="movements")
    note = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Un mouvement de caisse enregistré ne peut pas être modifié : passez une écriture inverse.")
        super().save(*args, **kwargs)
        self.reference = f"MVT-{self.created_at:%y%m%d}-{self.pk:07d}"
        CashMovement.objects.filter(pk=self.pk).update(reference=self.reference)

    def delete(self, *args, **kwargs):
        raise ValidationError("Un mouvement de caisse ne peut pas être supprimé.")


class RevenueCategory(TimeStamped):
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="revenue_categories")
    label = models.CharField("Libellé", max_length=150)
    tariff = models.DecimalField("Tarif", max_digits=12, decimal_places=0, default=0)
    accounting_code = models.CharField("Catégorie comptable", max_length=30, blank=True)
    is_active = models.BooleanField("Active", default=True)

    class Meta:
        ordering = ["label"]
        constraints = [models.UniqueConstraint(fields=["school", "label"], name="uniq_revenue_category_label")]

    def __str__(self):
        return self.label


class ExpenseCategory(TimeStamped):
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="expense_categories")
    label = models.CharField("Libellé", max_length=150)
    accounting_code = models.CharField("Catégorie comptable", max_length=30, blank=True)
    is_active = models.BooleanField("Active", default=True)

    class Meta:
        ordering = ["label"]
        constraints = [models.UniqueConstraint(fields=["school", "label"], name="uniq_expense_category_label")]

    def __str__(self):
        return self.label


class MobileMoneyFeeRule(TimeStamped):
    """Frais Mobile Money paramétrables par opérateur : pourcentage + montant fixe, et compte bénéficiaire."""
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="fee_rules")
    method = models.CharField("Opérateur", max_length=15, choices=[(k, v) for k, v in PAYMENT_METHODS if k in MOBILE_MONEY or k == "cinetpay"])
    fee_percent = models.DecimalField("Frais (%)", max_digits=5, decimal_places=2, default=0)
    fixed_fee = models.DecimalField("Frais fixes (FCFA)", max_digits=10, decimal_places=0, default=0)
    account = models.ForeignKey(FinancialAccount, null=True, blank=True, on_delete=models.SET_NULL, related_name="fee_rules",
                                help_text="Compte bénéficiaire crédité par ce moyen de paiement.")
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["school", "method"], name="uniq_fee_rule_method")]

    def compute(self, amount):
        return (Decimal(amount) * self.fee_percent / Decimal(100)).quantize(Decimal("1")) + self.fixed_fee


class Refund(TimeStamped):
    STATUS = [("requested", "Demandé"), ("paid", "Remboursé"), ("rejected", "Rejeté")]
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="refunds")
    reference = models.CharField(max_length=30, unique=True, null=True, blank=True, editable=False)
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="refunds")
    amount = models.DecimalField("Montant à rembourser", max_digits=12, decimal_places=0)
    reason = models.CharField("Motif", max_length=255)
    method = models.CharField("Mode de remboursement", max_length=15, choices=PAYMENT_METHODS, default="cash")
    account = models.ForeignKey(FinancialAccount, null=True, blank=True, on_delete=models.PROTECT, related_name="refunds")
    proof = models.FileField("Justificatif", upload_to="refunds/proofs/", null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS, default="requested")
    requested_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    validated_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    refund_date = models.DateTimeField(null=True, blank=True)
    review_comment = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if not self.reference:
            self.reference = f"RMB-{self.created_at:%y%m}-{self.pk:06d}"
            Refund.objects.filter(pk=self.pk).update(reference=self.reference)


class Transfer(TimeStamped):
    STATUS = [("pending", "En attente"), ("validated", "Validé"), ("rejected", "Rejeté")]
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="transfers")
    reference = models.CharField(max_length=30, unique=True, null=True, blank=True, editable=False)
    source = models.ForeignKey(FinancialAccount, on_delete=models.PROTECT, related_name="transfers_out")
    destination = models.ForeignKey(FinancialAccount, on_delete=models.PROTECT, related_name="transfers_in")
    amount = models.DecimalField(max_digits=14, decimal_places=0)
    date = models.DateField(default=timezone.localdate)
    reason = models.CharField(max_length=255)
    status = models.CharField(max_length=10, choices=STATUS, default="pending")
    initiated_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    validated_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    review_comment = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if not self.reference:
            self.reference = f"TRF-{self.created_at:%y%m}-{self.pk:06d}"
            Transfer.objects.filter(pk=self.pk).update(reference=self.reference)


class Receipt(TimeStamped):
    """Reçu numérique : jamais modifié après émission. Une erreur = annulation du reçu + nouvel encaissement."""
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="receipts")
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="receipts")
    number = models.CharField(max_length=40, unique=True)
    verification_code = models.CharField(max_length=40, unique=True)
    issued_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    amount = models.DecimalField(max_digits=12, decimal_places=0)
    balance_after = models.DecimalField(max_digits=14, decimal_places=0, default=0)
    status = models.CharField(max_length=10, choices=[("valid", "Valide"), ("cancelled", "Annulé")], default="valid")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=255, blank=True)
    print_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-created_at"]


class FinanceSettings(TimeStamped):
    """Seuils définis par la direction (un enregistrement par auto-école)."""
    school = models.OneToOneField("schools.School", on_delete=models.CASCADE, related_name="finance_settings")
    expense_auto_approve_limit = models.DecimalField("Dépense approuvée automatiquement jusqu'à (FCFA, 0 = jamais)", max_digits=12,
                                                    decimal_places=0, default=0)
    suspicious_amount = models.DecimalField("Montant Mobile Money jugé suspect (FCFA, 0 = désactivé)", max_digits=12,
                                            decimal_places=0, default=0)
    suspicious_refund_amount = models.DecimalField("Remboursement jugé inhabituel (FCFA, 0 = désactivé)", max_digits=12,
                                                   decimal_places=0, default=0)


class ReminderLog(models.Model):
    school = models.ForeignKey("schools.School", on_delete=models.CASCADE, related_name="payment_reminders")
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="reminders")
    channels = models.JSONField(default=list)
    message = models.TextField(blank=True)
    sent_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-sent_at"]


class CashPermission(TimeStamped):
    """Surcharges individuelles des droits fins de caisse (clé -> true/false). Absent = valeur par défaut du rôle."""
    user = models.OneToOneField("accounts.User", on_delete=models.CASCADE, related_name="cash_permission")
    overrides = models.JSONField(default=dict, blank=True)
