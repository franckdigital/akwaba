"""Comptes de démonstration des examinateurs des stores, et modèles de messages WhatsApp (Meta)."""
import json
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.learners.models import Learner
from apps.practice.models import Lesson
from apps.schools.models import Plan, School, Training
from apps.subscriptions.services import learner_has_access

PWD = "Revue-Test-12345"


class ReviewAccountsTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()     # limite de connexions (throttling) partagée avec les autres tests
        self.school = School.objects.create(legal_name="Akwaba", commercial_name="Akwaba Treichville", subscription_required=True)
        Training.objects.create(school=self.school, category="B", name="Permis B", price=150000)

    def run_cmd(self):
        out = StringIO()
        call_command("create_review_accounts", "--school", str(self.school.pk), "--password", PWD, stdout=out)
        return out.getvalue()

    def login(self, email):
        return APIClient().post("/api/auth/login/", {"identifier": email, "password": PWD}, format="json")

    def test_accounts_active_with_full_free_access(self):
        out = self.run_cmd()
        self.assertIn(PWD, out)
        for email in ("review.apprenant@ae-akwabatreich.com", "review.moniteur@ae-akwabatreich.com"):
            self.assertEqual(self.login(email).status_code, 200, email)
        learner = Learner.objects.get(user__email="review.apprenant@ae-akwabatreich.com")
        for feature in ("quizzes", "exams", "courses"):
            self.assertTrue(learner_has_access(learner, feature), feature)
        self.assertEqual(Lesson.objects.filter(learner=learner, status="done").count(), 3)
        self.assertEqual(Lesson.objects.filter(learner=learner, status="planned").count(), 3)
        self.assertFalse(learner.invoices.exists() if hasattr(learner, "invoices") else False)   # rien à payer

    def test_free_plan_hidden_from_catalogue(self):
        self.run_cmd()
        from apps.core.management.commands.create_review_accounts import PLAN_NAME
        plan = Plan.objects.get(name=PLAN_NAME)
        self.assertFalse(plan.is_active)
        c = APIClient()
        c.force_authenticate(User.objects.get(email="review.apprenant@ae-akwabatreich.com"))
        rows = c.get("/api/plans/").json()
        rows = rows.get("results", rows)
        self.assertNotIn(plan.pk, [r["id"] for r in rows])

    def test_rerun_unlocks_and_recreates_after_account_deletion(self):
        from apps.accounts.services import delete_account
        self.run_cmd()
        u = User.objects.get(email="review.apprenant@ae-akwabatreich.com")
        delete_account(u)                         # un examinateur teste la suppression de compte
        self.assertEqual(self.login("review.apprenant@ae-akwabatreich.com").status_code, 401)
        self.run_cmd()
        self.assertEqual(self.login("review.apprenant@ae-akwabatreich.com").status_code, 200)
        m = User.objects.get(email="review.moniteur@ae-akwabatreich.com")
        User.objects.filter(pk=m.pk).update(failed_attempts=3, is_active=False)
        self.run_cmd()
        self.assertEqual(self.login("review.moniteur@ae-akwabatreich.com").status_code, 200)
        self.assertEqual(Learner.objects.filter(user__email="review.apprenant@ae-akwabatreich.com").count(), 1)


@override_settings(WHATSAPP_PROVIDER="meta", WHATSAPP_ACCESS_TOKEN="tok", WHATSAPP_PHONE_NUMBER_ID="123",
                   WHATSAPP_TEMPLATE_PAYMENT="rappel_paiement", WHATSAPP_TEMPLATE_LANG="fr")
class WhatsAppTemplateTests(TestCase):
    def test_template_payload(self):
        from apps.core import messaging
        with mock.patch.object(messaging, "_post", return_value=(200, "{}")) as post:
            ok = messaging.send_text("whatsapp", "0711111111", "ignoré",
                                     template=("rappel_paiement", ["Awa", "170 000", "Akwaba", "ligne 1\nligne 2", "https://x"]))
        self.assertTrue(ok)
        payload = json.loads(post.call_args[0][1])
        self.assertEqual(payload["to"], "2250711111111")
        self.assertEqual(payload["type"], "template")
        self.assertEqual(payload["template"]["name"], "rappel_paiement")
        self.assertEqual(payload["template"]["language"], {"code": "fr"})
        params = [p["text"] for p in payload["template"]["components"][0]["parameters"]]
        self.assertEqual(params[3], "ligne 1 ligne 2")      # Meta refuse les retours à la ligne dans une variable

    def test_failed_delivery_is_recorded(self):
        import urllib.error
        from apps.core import messaging
        from apps.core.notify import notify
        school = School.objects.create(legal_name="A")
        u = User.objects.create_user("w@a.ci", "Passw0rd!x", role="learner", school=school, phone="0711111111")
        with mock.patch.object(messaging, "_post", side_effect=urllib.error.URLError("refus")):
            notes = notify(u, "payment_reminder", "Rappel", "x", channels=("whatsapp",), use_settings=False,
                           whatsapp_template=("rappel_paiement", ["a", "b", "c", "d", "e"]))
        self.assertEqual(notes[0].status, "failed")


class WhatsAppNotConfiguredTests(TestCase):
    def test_logged_when_no_provider(self):
        from apps.core.notify import notify
        school = School.objects.create(legal_name="A")
        u = User.objects.create_user("w@a.ci", "Passw0rd!x", role="learner", school=school, phone="0711111111")
        with override_settings(WHATSAPP_PROVIDER="log"):
            notes = notify(u, "payment_reminder", "Rappel", "x", channels=("whatsapp",), use_settings=False)
        self.assertEqual(notes[0].status, "logged")
