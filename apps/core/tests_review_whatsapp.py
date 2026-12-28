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


from apps.core.tests import Base  # noqa: E402


class PushTests(Base):
    """Notifications push : enregistrement du téléphone, envoi groupé par paquets, jamais de lien de paiement."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        super().setUp()

    def client_for(self, user):
        return self.as_user(user)

    def test_register_unregister_device(self):
        from apps.core.models import PushDevice
        c = self.client_for(self.lu)
        self.assertEqual(c.post("/api/push-devices/", {"token": "nimporte"}, format="json").status_code, 400)
        r = c.post("/api/push-devices/", {"token": "ExponentPushToken[abc]", "platform": "ios"}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertTrue(PushDevice.objects.get(token="ExponentPushToken[abc]").is_active)
        c.post("/api/push-devices/unregister/", {"token": "ExponentPushToken[abc]"}, format="json")
        self.assertFalse(PushDevice.objects.get(token="ExponentPushToken[abc]").is_active)

    @override_settings(PUSH_PROVIDER="expo")
    def test_daily_reminders_grouped_and_batched_without_link(self):
        from datetime import timedelta
        from unittest import mock
        from django.utils import timezone
        from apps.billing.models import Invoice
        from apps.billing.services import make_installments, send_installment_reminders
        from apps.core.models import PushDevice
        PushDevice.objects.create(user=self.lu, token="ExponentPushToken[x]")
        inv = Invoice.objects.create(school=self.school, learner=self.learner, total=90000)
        today = timezone.localdate()
        make_installments(inv, 3, today - timedelta(days=1))
        inv2 = Invoice.objects.create(school=self.school, learner=self.learner, total=20000)
        make_installments(inv2, 1, today + timedelta(days=2))
        with mock.patch("apps.core.push.deliver") as deliver:
            self.assertEqual(send_installment_reminders(today), 1)       # un seul message pour l'apprenant
        self.assertEqual(deliver.call_count, 1)                           # un seul envoi groupé
        msgs = deliver.call_args[0][0]
        self.assertEqual(len(msgs), 1)
        self.assertNotIn("http", msgs[0]["body"])
        self.assertEqual(msgs[0]["data"]["screen"], "Finance")

    def test_dead_tokens_deactivated(self):
        import json
        from unittest import mock
        from apps.core import push
        from apps.core.models import PushDevice
        PushDevice.objects.create(user=self.lu, token="ExponentPushToken[dead]")
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps(
            {"data": [{"status": "error", "details": {"error": "DeviceNotRegistered"}}]}).encode()
        with mock.patch("urllib.request.urlopen", return_value=resp):
            push.deliver([{"to": "ExponentPushToken[dead]", "title": "t", "body": "b"}])
        self.assertFalse(PushDevice.objects.get().is_active)
