"""Paramétrage initial du module de caisse : comptes, caisse, catégories de recettes/dépenses, frais Mobile Money,
seuils et comptes de démonstration (caissier, responsable financier, auditeur). Idempotent.
Usage : python manage.py seed_caisse [--school ID]"""
from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import User
from apps.billing.models import (CashRegister, ExpenseCategory, FinanceSettings, FinancialAccount, MobileMoneyFeeRule, RevenueCategory)
from apps.schools.models import School

REVENUE = [("Frais d'inscription", 25000), ("Frais de formation au Code de la route", 50000), ("Frais de formation pratique", 100000),
           ("Frais de conduite", 5000), ("Frais de dossier", 10000), ("Frais d'examen", 25000), ("Frais de visite médicale", 15000),
           ("Frais de renouvellement ou de reprise", 20000), ("Frais de duplicata", 5000), ("Autres prestations", 0)]
EXPENSES = ["Fournitures de bureau", "Carburant", "Entretien des véhicules", "Réparation des véhicules", "Charges administratives",
            "Électricité et eau", "Internet et télécommunications", "Rémunérations et indemnités", "Frais de déplacement",
            "Achats de matériel", "Autres dépenses"]
WALLETS = [("orange_money", "Compte Orange Money", "1.5"), ("mtn_momo", "Compte MTN Money", "1.5"), ("moov_money", "Compte Moov Money", "1.5"),
           ("wave", "Compte Wave", "1.0")]
PASSWORD = "Akwaba@2026"


class Command(BaseCommand):
    help = "Initialise le module de caisse (comptes, catégories, frais, seuils, utilisateurs de démonstration)."

    def add_arguments(self, parser):
        parser.add_argument("--school", type=int, help="ID de l'auto-école (défaut : la première active)")
        parser.add_argument("--no-users", action="store_true", help="Production : ne crée AUCUN compte de démonstration")

    def handle(self, *args, **opts):
        school = School.objects.filter(pk=opts["school"]).first() if opts.get("school") else School.objects.filter(is_active=True).order_by("id").first()
        if school is None:
            raise CommandError("Aucune auto-école : lancez d'abord `seed_demo`.")
        cash, _ = FinancialAccount.objects.get_or_create(school=school, label="Caisse principale", defaults={"kind": "cash"})
        CashRegister.objects.get_or_create(school=school, name="Caisse principale", defaults={"account": cash})
        sec, _ = FinancialAccount.objects.get_or_create(school=school, label="Caisse secondaire", defaults={"kind": "cash"})
        CashRegister.objects.get_or_create(school=school, name="Caisse secondaire", defaults={"account": sec})
        FinancialAccount.objects.get_or_create(school=school, label="Compte bancaire", defaults={"kind": "bank"})
        for method, label, pct in WALLETS:
            acct, _ = FinancialAccount.objects.get_or_create(school=school, label=label, defaults={"kind": "mobile_money", "operator": method})
            MobileMoneyFeeRule.objects.get_or_create(school=school, method=method, defaults={"fee_percent": pct, "account": acct})
        for label, tariff in REVENUE:
            RevenueCategory.objects.get_or_create(school=school, label=label, defaults={"tariff": tariff})
        for label in EXPENSES:
            ExpenseCategory.objects.get_or_create(school=school, label=label)
        FinanceSettings.objects.get_or_create(school=school, defaults={"expense_auto_approve_limit": 10000, "suspicious_amount": 500000,
                                                                       "suspicious_refund_amount": 100000})
        for email, role, first in (() if opts.get("no_users") else (("caissier@ae-akwabatreich.com", "cashier", "Caissier"), ("financier@ae-akwabatreich.com", "finance_manager", "Financier"),
                                   ("auditeur@ae-akwabatreich.com", "auditor", "Auditeur"))):
            if not User.objects.filter(email=email).exists():
                User.objects.create_user(email, PASSWORD, first_name=first, last_name="Démo", role=role, school=school, email_verified=True)
        extra = "" if opts.get("no_users") else f" Comptes démo (mot de passe {PASSWORD}) : caissier@, financier@, auditeur@ae-akwabatreich.com"
        self.stdout.write(self.style.SUCCESS(f"Module de caisse initialisé pour « {school} ».{extra}"))
