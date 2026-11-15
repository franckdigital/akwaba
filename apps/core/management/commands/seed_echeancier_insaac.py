"""Jeu de données pour tester les échéanciers de paiement du permis de conduire (cas INSAAC).

Scénarios :
  1. Cohorte « INSAAC - Promotion 2026-2028 (2 ans) » : 130 000 FCFA en 2 échéances annuelles de 65 000 FCFA.
       - Aya   : 1re année payée en totalité        -> échéance 1 « payée », échéance 2 « à venir »
       - Moussa: 1re année payée partiellement      -> échéance 1 « partielle »/« en retard »
       - Fanta : aucun paiement                     -> échéance 1 « en retard »
  2. Cohorte « INSAAC - Dernière année 2026-2027 (1 an) » : totalité (130 000 FCFA) sur 1 an, en 1 seule échéance.
       - Kevin : paiement du total                  -> facture « payée »
       - Rosine: aucun paiement                     -> échéance « à venir »

Chaque cohorte a son code d'adhésion (join_code), auquel est lié l'échéancier (contrat -> installments_count).
Idempotent : relancer la commande ne duplique rien. Usage : python manage.py seed_echeancier_insaac
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.billing.models import Invoice, InvoiceLine, Payment
from apps.billing.services import make_installments, reallocate
from apps.learners.models import Learner
from apps.organizations.models import Cohort, Contract, Organization
from apps.schools.models import School, Training

TOTAL = 130000
YEAR = 65000

# (nom, prénoms, téléphone, e-mail, montant déjà payé)
TWO_YEARS = [
    ("Koffi", "Aya", "+2250701010101", "aya.koffi@example.ci", YEAR),
    ("Traoré", "Moussa", "+2250702020202", "moussa.traore@example.ci", 30000),
    ("Yao", "Fanta", "+2250703030303", "fanta.yao@example.ci", 0),
]
ONE_YEAR = [
    ("Gbané", "Kevin", "+2250704040404", "kevin.gbane@example.ci", TOTAL),
    ("Kouassi", "Rosine", "+2250705050505", "rosine.kouassi@example.ci", 0),
]


class Command(BaseCommand):
    help = "Crée l'organisation INSAAC, ses 2 cohortes (2 ans / dernière année), contrats, apprenants, factures, échéanciers et paiements de test."

    @transaction.atomic
    def handle(self, *args, **opts):
        school = School.objects.filter(is_active=True).order_by("id").first()
        if school is None:
            raise CommandError("Aucune auto-école active : lancez d'abord `seed_demo`.")
        today = timezone.localdate()
        training = Training.objects.filter(school=school, category="B").first() or Training.objects.create(
            school=school, category="B", name="Permis de conduire B - Formation complète", theory_hours=20,
            practical_hours=20, duration_days=60, price=TOTAL, program="Code + conduite")

        org, _ = Organization.objects.get_or_create(
            school=school, name="INSAAC", defaults={"org_type": "school", "contact_name": "Scolarité INSAAC",
                                                   "phone": "+2250700001111", "email": "scolarite@insaac.example.ci",
                                                   "negotiated_price": TOTAL})

        self._scenario(school, org, training, today, label="INSAAC - Promotion 2026-2028 (2 ans)", ref="CT-INSAAC-2Y",
                       installments=2, interval_days=365, first_due=today - timedelta(days=10), duration_days=730,
                       learners=TWO_YEARS)
        self._scenario(school, org, training, today, label="INSAAC - Dernière année 2026-2027 (1 an)", ref="CT-INSAAC-1Y",
                       installments=1, interval_days=365, first_due=today + timedelta(days=300), duration_days=365,
                       learners=ONE_YEAR)
        self.stdout.write(self.style.SUCCESS("Échéanciers INSAAC créés."))

    def _scenario(self, school, org, training, today, label, ref, installments, interval_days, first_due, duration_days, learners):
        contract, _ = Contract.objects.get_or_create(
            school=school, reference=ref,
            defaults=dict(organization=org, training=training, category="B", beneficiaries_count=len(learners),
                          unit_price=TOTAL, organization_contribution=0, installments_count=installments,
                          status="active", start_date=today, end_date=today + timedelta(days=duration_days)))
        cohort, _ = Cohort.objects.get_or_create(
            school=school, name=label,
            defaults=dict(organization=org, contract=contract, training=training, start_date=today,
                          end_date=today + timedelta(days=duration_days), capacity=50, location="Treichville", status="running"))
        for last, first, phone, email, paid in learners:
            learner, _ = Learner.objects.get_or_create(
                school=school, last_name=last, first_name=first, cohort=cohort,
                defaults=dict(organization=org, training=training, category="B", source="organization", status="registered",
                              phone=phone, email=email))
            if Invoice.objects.filter(contract=contract, learner=learner, kind="invoice").exists():
                continue
            inv = Invoice.objects.create(school=school, learner=learner, contract=contract, cohort=cohort,
                                         title=f"{label} - échéancier", total=contract.learner_contribution,
                                         issue_date=today, due_date=first_due)
            InvoiceLine.objects.create(invoice=inv, description=training.name, quantity=1, unit_price=inv.total)
            make_installments(inv, installments, first_due, interval_days=interval_days)
            if paid:
                p = Payment.objects.create(school=school, invoice=inv, method="cash", amount=paid, status="confirmed",
                                           payer_phone=phone, paid_at=timezone.now(), reference=f"SEED-{ref}-{last.upper()}")
                p.receipt_number = f"REC-{school.id}-{today:%Y%m}-{p.pk:06d}"
                p.save(update_fields=["receipt_number"])
                inv.recompute()
                reallocate(inv)
        self.stdout.write(f"  {label} — code d'adhésion : {cohort.join_code or '(aucun)'} — {installments} échéance(s) de {int(contract.learner_contribution) // installments} FCFA")
