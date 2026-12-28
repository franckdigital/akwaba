"""Lien de paiement d'un devis particulier, utilisable sans connexion."""
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient

from apps.admissions.models import IndividualQuote
from apps.admissions.services import payment_link, send_quote
from apps.core.tests import Base
from apps.schools.models import Plan
from apps.subscriptions import paylink
from apps.subscriptions.models import LearnerSubscription, PromoCode, SubscriptionOrder


@override_settings(DEBUG=True, CINETPAY_MOCK=True)
class PayLinkTests(Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.plan = Plan.objects.create(audience="individual", school=self.school, name="Nouveau permis", price=15000,
                                        billing_cycle="yearly", linked_offer="new_license")
        self.quote = IndividualQuote.objects.create(school=self.school, offer="new_license", learner=self.learner, last_name="K",
                                                    first_name="Awa", categories_requested=["B"], status="quoted",
                                                    base_price=150000, paid_amount=50000, email="awa@ex.ci")
        self.token = paylink.make_token(self.quote)
        self.anon = APIClient()

    def url(self, step=""):
        return f"/api/pay/{self.token}/" + (f"{step}/" if step else "")

    def test_summary_without_login(self):
        r = self.anon.get(self.url())
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertEqual((d["state"], int(float(d["amount"])), d["first_name"], d["plan"]["name"]), ("payable", 100000, "Awa", "Nouveau permis"))
        self.assertNotIn("email", d)                                     # aucune donnée personnelle superflue

    def test_full_payment_flow_without_login(self):
        r = self.anon.post(self.url("checkout"), {"phone": "0707070707"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIn("pay=", r.json()["redirect_url"])                  # le retour CinetPay revient sur la page publique
        order_id = r.json()["order"]
        self.assertEqual(self.anon.post(self.url("mock-confirm"), {"order": order_id}, format="json").json()["status"], "paid")
        self.assertEqual(self.anon.post(self.url("verify"), {"order": order_id}, format="json").json()["status"], "paid")
        self.assertTrue(LearnerSubscription.objects.filter(learner=self.learner, status="active").exists())
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.status, "accepted")
        self.assertEqual(self.anon.get(self.url()).json()["state"], "paid")   # le lien devient inutile une fois réglé

    def test_promo_code_on_paylink(self):
        PromoCode.objects.create(school=self.school, code="PERMIS10", value=10)
        pv = self.anon.post(self.url("preview"), {"promo_code": "permis10"}, format="json").json()
        self.assertEqual((int(pv["discount"]), int(pv["amount"])), (10000, 90000))
        self.anon.post(self.url("checkout"), {"phone": "0707070707", "promo_code": "permis10"}, format="json")
        self.assertEqual(int(SubscriptionOrder.objects.get().amount), 90000)

    def test_forged_expired_or_outdated_links_refused(self):
        self.assertEqual(APIClient().get("/api/pay/faux-lien/").status_code, 404)
        self.quote.negotiated_price = 120000                               # le prix change : l'ancien lien n'est plus valable
        self.quote.save()
        r = self.anon.get(self.url())
        self.assertEqual(r.status_code, 404)
        self.assertIn("montant", r.json()["message"])

    def test_link_cannot_touch_other_learners_orders(self):
        other = SubscriptionOrder.objects.create(school=self.school, audience="individual", plan=self.plan, amount=1)
        self.assertEqual(self.anon.post(self.url("verify"), {"order": other.pk}, format="json").status_code, 404)

    def test_quote_message_contains_link(self):
        send_quote(self.quote, "email")
        self.assertIn(f"/payer/", mail.outbox[-1].body)
        self.assertTrue(payment_link(self.quote).startswith("http"))

    def test_no_link_when_nothing_payable_online(self):
        self.plan.is_active = False
        self.plan.save()
        self.assertEqual(payment_link(self.quote), "")
        self.assertEqual(self.anon.get(self.url()).json()["state"], "unavailable")

    def test_staff_sees_link_learner_does_not(self):
        rows = self.as_user(self.director).get("/api/individual-quotes/").json()
        rows = rows.get("results", rows)
        self.assertTrue(rows[0]["payment_link"])

    def test_sent_message_also_in_learner_account_without_link(self):
        send_quote(self.quote, "email")
        c = self.as_user(self.lu)
        notes = c.get("/api/notifications/").json()
        notes = notes.get("results", notes)
        self.assertEqual(len(notes), 1)                                    # une seule ligne, pas une par canal
        n = notes[0]
        self.assertEqual((n["channel"], n["event"]), ("inapp", "quote_quoted"))
        self.assertNotIn("/payer/", n["message"])                          # jamais de lien dans l'application
        self.assertIn("E-mail", n["sent_via_labels"])
        self.assertIn("/payer/", n["web_action"]["url"])                   # bouton réservé au site
        self.assertEqual(c.get("/api/notifications/unread-count/").json()["count"], 1)
        row = c.get("/api/my-quotes/").json()[0]
        self.assertEqual(len(row["messages"]), 1)
        self.assertNotIn("/payer/", row["messages"][0]["message"])

    def test_external_only_alert_gets_inapp_copy(self):
        from apps.core.notify import notify
        notify(self.lu, "payment_reminder", "Rappel", "Dans l'app", channels=("email",),
               external_message="Par e-mail : https://site/my-subscription", use_settings=False)
        notes = self.as_user(self.lu).get("/api/notifications/").json()
        notes = notes.get("results", notes)
        self.assertEqual([(n["message"], n["sent_via"]) for n in notes], [("Dans l'app", "email")])
