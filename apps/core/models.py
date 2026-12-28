from django.conf import settings
from django.db import models


class TimeStamped(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class AuditLog(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    user_label = models.CharField(max_length=200, blank=True)
    action = models.CharField(max_length=40)
    model = models.CharField(max_length=100, blank=True)
    object_id = models.CharField(max_length=64, blank=True)
    object_repr = models.CharField(max_length=255, blank=True)
    old_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    school_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]


ALERT_EVENTS = [
    ("registration", "Inscription reçue (accusé au candidat)"),
    ("registration_pending", "Nouvelle inscription à approuver (secrétariat)"),
    ("registration_approved", "Inscription approuvée (candidat)"),
    ("registration_rejected", "Inscription refusée, avec le motif (candidat)"),
    ("quote_approved", "Demande de devis approuvée (candidat)"),
    ("quote_rejected", "Demande de devis rejetée, avec le motif (candidat)"),
    ("quote_correction", "Demande de devis à corriger (candidat)"),
    ("quote_quoted", "Devis chiffré disponible (candidat)"),
    ("individual_quote", "Nouvelle demande de devis individuel (secrétariat)"),
    ("quote_request", "Nouvelle demande de devis entreprise (secrétariat)"),
    ("recycling_reminder", "Relance recyclage (candidat)"),
    ("new_lesson", "Nouvelle séance programmée"),
    ("planning_change", "Changement de planning"),
    ("result", "Résultat de QCM"),
    ("exam_result", "Résultat d'examen"),
    ("certificate_ready", "Certificat disponible"),
    ("payment_confirmed", "Paiement confirmé"),
    ("schedule_settled", "Facture soldée"),
    ("installment_due_soon", "Rappel d'échéance à venir"),
    ("installment_late", "Échéance en retard"),
    ("subscription_active", "Abonnement activé"),
    ("subscription_failed", "Échec de paiement d'abonnement"),
    ("subscription_expiring", "Abonnement bientôt expiré"),
    ("subscription_suspended", "Abonnement suspendu"),
    ("verification", "Code de vérification"),
    # module de caisse
    ("payment_failed", "Paiement échoué (caissier)"),
    ("payment_received", "Nouveau paiement reçu (responsable financier)"),
    ("payment_reminder", "Rappel de paiement (candidat)"),
    ("invoice_unpaid", "Facture impayée (administration)"),
    ("expense_submitted", "Dépense soumise (responsable financier)"),
    ("expense_validated", "Dépense validée ou rejetée (demandeur)"),
    ("cash_gap", "Écart de caisse constaté (responsable financier)"),
    ("cash_closed", "Clôture de caisse effectuée (direction)"),
    ("refund_requested", "Demande de remboursement (direction)"),
    ("momo_suspect", "Transaction Mobile Money suspecte (responsable financier)"),
    ("contact_message", "Nouveau message « Nous contacter » (secrétariat)"),
]
DEFAULT_ALERT_CHANNELS = {
    "registration": ["inapp"], "registration_pending": ["inapp"], "registration_approved": ["inapp", "email", "whatsapp"],
    "registration_rejected": ["inapp", "email", "whatsapp"], "quote_approved": ["email", "whatsapp"],
    "quote_rejected": ["email", "whatsapp"], "quote_correction": ["email", "whatsapp"], "quote_quoted": ["email", "whatsapp"],
    "individual_quote": ["inapp"], "quote_request": ["inapp"], "recycling_reminder": ["email", "whatsapp"],
    "new_lesson": ["inapp", "sms"], "planning_change": ["inapp", "sms"], "result": ["inapp"], "exam_result": ["inapp"],
    "certificate_ready": ["inapp", "email", "sms"], "payment_confirmed": ["inapp", "sms"], "schedule_settled": ["inapp"],
    "installment_due_soon": ["inapp", "sms", "whatsapp", "email"], "installment_late": ["inapp", "sms", "whatsapp", "email"], "subscription_active": ["inapp"],
    "subscription_failed": ["inapp"], "subscription_expiring": ["inapp", "sms"], "subscription_suspended": ["inapp", "sms"],
    "verification": ["email", "sms"],
    "payment_failed": ["inapp"], "payment_received": ["inapp"], "payment_reminder": ["inapp", "sms", "whatsapp"],
    "invoice_unpaid": ["inapp"], "expense_submitted": ["inapp"], "expense_validated": ["inapp"], "cash_gap": ["inapp", "email"],
    "cash_closed": ["inapp"], "refund_requested": ["inapp", "email"], "momo_suspect": ["inapp", "email"], "contact_message": ["inapp", "email"],
}


class AlertSetting(TimeStamped):
    """Paramétrage, depuis l'admin, des canaux de diffusion (et de l'activation) de chaque type d'alerte.
    Une ligne school=null sert de réglage global par défaut ; une ligne propre à une auto-école la surcharge."""
    school = models.ForeignKey("schools.School", null=True, blank=True, on_delete=models.CASCADE, related_name="alert_settings")
    event = models.CharField(max_length=40, choices=ALERT_EVENTS)
    is_active = models.BooleanField(default=True)
    channels = models.JSONField(default=list, blank=True, help_text='["inapp", "email", "sms", "whatsapp", "push"]')
    subject = models.CharField("Objet / titre personnalisé", max_length=200, blank=True,
                               help_text="Variables : {titre} {message} {nom}. Vide = texte par défaut.")
    body = models.TextField("Message personnalisé", blank=True,
                            help_text="Variables : {titre} {message} {nom}. Vide = texte par défaut.")

    class Meta:
        ordering = ["event"]
        constraints = [models.UniqueConstraint(fields=["school", "event"], name="uniq_alert_setting_school_event")]

    def __str__(self):
        return f"{self.get_event_display()} ({self.school or 'global'})"


class Notification(models.Model):
    CHANNELS = [("inapp", "Application"), ("push", "Push"), ("sms", "SMS"), ("email", "E-mail"), ("whatsapp", "WhatsApp")]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications")
    channel = models.CharField(max_length=10, choices=CHANNELS, default="inapp")
    event = models.CharField(max_length=40)
    title = models.CharField(max_length=200)
    message = models.TextField(blank=True)
    is_read = models.BooleanField(default=False)
    status = models.CharField(max_length=10, default="sent")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class ContactMessage(models.Model):
    """Message envoyé depuis la page publique « Nous contacter » (site web ou application mobile)."""
    SOURCES = [("web", "Site web"), ("mobile", "Application mobile")]
    school = models.ForeignKey("schools.School", null=True, blank=True, on_delete=models.SET_NULL, related_name="contact_messages")
    name = models.CharField("Nom", max_length=150)
    email = models.EmailField("E-mail", blank=True)
    phone = models.CharField("Téléphone", max_length=30, blank=True)
    subject = models.CharField("Objet", max_length=200, blank=True)
    message = models.TextField("Message")
    source = models.CharField(max_length=10, choices=SOURCES, default="web")
    is_handled = models.BooleanField("Traité", default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} — {self.subject or self.message[:40]}"
