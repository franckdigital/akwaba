"""Comptes de démonstration pour les examinateurs d'Apple (App Review) et de Google Play.

    python manage.py create_review_accounts [--school ID] [--password MOT_DE_PASSE]

Crée (ou remet à neuf) deux comptes actifs, sans aucun paiement à faire :
  - un apprenant  : accès gratuit d'un an à toutes les fonctions (cours, tests d'entraînement, examens blancs),
                    leçons de conduite effectuées et planifiées, aucune facture ni abonnement à payer ;
  - un moniteur   : son planning avec les leçons de l'apprenant de démonstration.

La commande peut être relancée à tout moment, par exemple avant chaque nouvelle soumission ou après qu'un
examinateur a testé la suppression de compte : elle recrée ce qui manque, réactive et déverrouille les comptes,
efface les tentatives de tests (pour repartir de zéro) et replanifie les leçons à venir.
L'accès offert passe par un plan masqué (inactif) : il n'apparaît dans aucun catalogue et ne peut pas être acheté.
"""
import secrets
import string
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.learners.models import Learner
from apps.practice.models import Instructor, Lesson
from apps.schools.models import Agency, Plan, School, Training
from apps.subscriptions.models import LearnerSubscription

LEARNER_EMAIL = "review.apprenant@ae-akwabatreich.com"
INSTRUCTOR_EMAIL = "review.moniteur@ae-akwabatreich.com"
PLAN_NAME = "Accès complet (démonstration)"   # affiché à l'apprenant dans « Mon accès »


def make_password():
    alphabet = string.ascii_letters + string.digits
    return "Revue-" + "".join(secrets.choice(alphabet) for _ in range(10))


class Command(BaseCommand):
    help = "Crée ou réactive les comptes de démonstration (apprenant et moniteur) pour les examinateurs des stores."

    def add_arguments(self, parser):
        parser.add_argument("--school", type=int, help="Id de l'auto-école (par défaut : la première)")
        parser.add_argument("--password", help="Mot de passe commun aux deux comptes (par défaut : généré)")

    @transaction.atomic
    def handle(self, *args, **opts):
        school = School.objects.filter(pk=opts["school"]).first() if opts.get("school") else School.objects.order_by("pk").first()
        if school is None:
            raise CommandError("Aucune auto-école trouvée (précisez --school).")
        training = (Training.objects.filter(school=school, category="B").order_by("pk").first()
                    or Training.objects.filter(school=school).order_by("pk").first())
        if training is None:
            raise CommandError("Cette auto-école n'a aucune formation : créez-en une (ex. Permis B) avant de relancer.")
        agency = Agency.objects.filter(school=school).order_by("pk").first()
        password = opts.get("password") or make_password()
        if len(password) < 10:
            raise CommandError("Mot de passe trop court (10 caractères minimum).")
        today = timezone.localdate()

        def account(email, role, first, last):
            user = User.objects.filter(email=email).first()
            if user is None:
                user = User.objects.create_user(email, password, role=role, school=school, first_name=first, last_name=last)
            user.set_password(password)
            user.role, user.school, user.first_name, user.last_name = role, school, first, last
            user.is_active, user.email_verified, user.phone_verified = True, True, True
            user.failed_attempts, user.locked_until = 0, None
            user.organization = None
            user.agency = agency
            user.save()
            return user

        # --- moniteur
        iu = account(INSTRUCTOR_EMAIL, "instructor", "Moniteur", "Démo")
        instructor = Instructor.objects.filter(user=iu).first() or Instructor(user=iu, school=school)
        instructor.agency, instructor.first_name, instructor.last_name = agency, "Moniteur", "Démo"
        instructor.email, instructor.categories, instructor.status = INSTRUCTOR_EMAIL, [training.category], "active"
        instructor.save()

        # --- apprenant (particulier, hors cohorte : aucun code cohorte demandé à la connexion)
        lu = account(LEARNER_EMAIL, "learner", "Apprenant", "Démo")
        learner = Learner.objects.filter(user=lu).first() or Learner(user=lu, school=school)
        learner.agency, learner.training, learner.category = agency, training, training.category
        learner.first_name, learner.last_name, learner.email = "Apprenant", "Démo", LEARNER_EMAIL
        learner.status, learner.approval_status = "in_training", "approved"
        learner.organization = learner.cohort = None
        learner.save()

        # --- accès gratuit à toutes les fonctions, via un plan masqué (inactif = absent des catalogues)
        plan, _ = Plan.objects.get_or_create(school=school, name=PLAN_NAME, defaults={"audience": "individual"})
        plan.audience, plan.price, plan.billing_cycle, plan.is_active, plan.category = "individual", 0, "yearly", False, ""
        plan.includes_quizzes = plan.includes_exams = plan.includes_courses = True
        plan.description = "Accès offert aux examinateurs d'Apple et de Google. Ne pas activer."
        plan.save()
        LearnerSubscription.objects.filter(learner=learner, plan=plan).delete()
        LearnerSubscription.objects.create(school=school, learner=learner, plan=plan, start_date=today,
                                           end_date=today + timedelta(days=365), status="active", amount_paid=0)

        # --- tests : on repart de zéro (aucune limite de tentatives atteinte, aucun examen déjà réussi)
        learner.attempts.all().delete()

        # --- leçons de conduite : 3 effectuées, 3 planifiées avec le moniteur de démonstration
        Lesson.objects.filter(learner=learner).delete()
        base = timezone.now().replace(hour=9, minute=0, second=0, microsecond=0)
        for days, status in ((-9, "done"), (-6, "done"), (-3, "done"), (1, "planned"), (3, "planned"), (6, "planned")):
            start = base + timedelta(days=days)
            Lesson.objects.create(school=school, kind="practical", learner=learner, instructor=instructor, start=start,
                                  end=start + timedelta(hours=1), location="Agence de Treichville", status=status,
                                  observations="Bonne maîtrise du véhicule." if status == "done" else "")

        self.stdout.write(self.style.SUCCESS(f"Comptes de démonstration prêts — auto-école : {school}"))
        self.stdout.write(f"  Apprenant : {LEARNER_EMAIL}")
        self.stdout.write(f"  Moniteur  : {INSTRUCTOR_EMAIL}")
        self.stdout.write(f"  Mot de passe (les deux comptes) : {password}")
        self.stdout.write(f"  Accès gratuit jusqu'au {today + timedelta(days=365):%d/%m/%Y}.")
        self.stdout.write("Reportez ces identifiants dans App Store Connect (App Review Information) et dans la "
                          "Play Console (Accès à l'application). Relancez la commande avant chaque soumission.")
