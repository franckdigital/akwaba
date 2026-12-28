"""Codes promotionnels sur les offres : paramétrage depuis l'administration et application au paiement."""
from datetime import timedelta

from django.test import override_settings
from django.utils import timezone

from apps.billing.models import Invoice
from apps.core.tests import Base, make_user
from apps.organizations.models import Cohort, Organization
from apps.schools.models import Plan
from apps.subscriptions.models import LearnerSubscription, PromoCode, SubscriptionOrder


@override_settings(DEBUG=True, CINETPAY_MOCK=True)
class PromoCodeTests(Base):
    def setUp(self):
        super().setUp()
        self.ip = Plan.objects.create(audience="individual", school=self.school, name="Mensuel", price=20000, billing_cycle="monthly")
        self.ip2 = Plan.objects.create(audience="individual", school=self.school, name="Annuel", price=100000, billing_cycle="yearly")
        self.op = Plan.objects.create(audience="organization", school=self.school, name="Équipe", price=90000, billing_cycle="quarterly",
                                      max_cohorts=1, included_beneficiaries=2)
        self.org = Organization.objects.create(school=self.school, name="ABC")
        self.orgadmin = make_user("oa@abc.ci", "org_admin", self.school, organization=self.org)
        self.cohort = Cohort.objects.create(school=self.school, organization=self.org, training=self.training, name="C1")

    def admin_create(self, **data):
        body = {"code": "rentree25", "discount_type": "percent", "value": "25", "is_active": True, **data}
        return self.as_user(self.director).post("/api/promo-codes/", body, format="json")

    def buy(self, user, plan, **extra):
        return self.as_user(user).post("/api/subscription-orders/", {"plan": plan.id, "method": "cinetpay", "phone": "0707070707", **extra},
                                       format="json")

    def pay(self, user, order_id):
        return self.as_user(user).post(f"/api/subscription-orders/{order_id}/mock-confirm/", {"success": True}, format="json")

    # ---------------------------------------------------------------- administration
    def test_director_creates_code_scoped_to_school(self):
        r = self.admin_create()
        self.assertEqual(r.status_code, 201, r.content)
        promo = PromoCode.objects.get()
        self.assertEqual((promo.code, promo.school_id, promo.created_by_id), ("RENTREE25", self.school.id, self.director.id))
        self.assertEqual(self.admin_create().status_code, 400)                         # code déjà existant
        self.assertEqual(self.admin_create(code="X Y").status_code, 400)               # format invalide
        self.assertEqual(self.admin_create(code="CENT", value="150").status_code, 400)  # pourcentage > 100

    def test_only_admin_roles_manage_codes(self):
        for user in (self.lu, self.orgadmin):
            self.assertEqual(self.as_user(user).post("/api/promo-codes/", {"code": "HACK", "value": "100"}, format="json").status_code, 403)

    # ---------------------------------------------------------------- application au paiement
    def test_percent_code_reduces_order_and_invoice(self):
        self.admin_create()
        pv = self.as_user(self.lu).post("/api/subscription-orders/preview/", {"plan": self.ip.id, "promo_code": "rentree25"}, format="json")
        self.assertEqual(pv.status_code, 200, pv.content)
        self.assertEqual((int(pv.json()["amount_before"]), int(pv.json()["discount"]), int(pv.json()["amount"])), (20000, 5000, 15000))
        r = self.buy(self.lu, self.ip, promo_code="Rentree25")
        self.assertEqual(r.status_code, 201, r.content)
        order = SubscriptionOrder.objects.get()
        self.assertEqual((int(order.amount), int(order.discount_amount), order.promo_code.code), (15000, 5000, "RENTREE25"))
        inv = order.invoice
        self.assertEqual((int(inv.total), int(inv.discount_amount)), (15000, 5000))
        self.assertIn("RENTREE25", inv.discount_reason)
        self.pay(self.lu, order.id)
        inv.refresh_from_db()
        self.assertEqual(inv.status, "paid")

    def test_fixed_amount_code_never_below_zero_and_full_discount_activates(self):
        self.admin_create(code="OFFERT", discount_type="amount", value="50000")
        r = self.buy(self.lu, self.ip, promo_code="OFFERT")            # 50 000 de remise sur 20 000 : gratuit
        self.assertEqual(r.status_code, 201, r.content)
        order = SubscriptionOrder.objects.get()
        self.assertEqual((int(order.amount), int(order.discount_amount), order.status), (0, 20000, "paid"))
        self.assertTrue(LearnerSubscription.objects.filter(learner=self.learner, status="active").exists())

    def test_invalid_codes_are_refused(self):
        today = timezone.localdate()
        for kw in (dict(code="FINI", valid_until=str(today - timedelta(days=1))), dict(code="BIENTOT", valid_from=str(today + timedelta(days=1))),
                   dict(code="OFF", is_active=False), dict(code="ORGA", audience="organization"), dict(code="ANNUEL", plans=[self.ip2.id])):
            self.assertEqual(self.admin_create(**kw).status_code, 201, kw)
        for code in ("FINI", "BIENTOT", "OFF", "INCONNU", "ORGA", "ANNUEL"):
            r = self.buy(self.lu, self.ip, promo_code=code)
            self.assertEqual(r.status_code, 400, code)
            self.assertIn("promo_code", r.json(), code)
        self.assertFalse(SubscriptionOrder.objects.exists())             # aucune commande créée avec un code refusé
        self.assertEqual(self.buy(self.lu, self.ip2, promo_code="ANNUEL").status_code, 201)

    def test_usage_limits(self):
        self.admin_create(code="UNEFOIS", max_uses=1, max_uses_per_customer=1)
        order = self.buy(self.lu, self.ip, promo_code="UNEFOIS").json()["order"]
        self.pay(self.lu, order["id"])
        other = make_user("b@a.ci", "learner", self.school)
        from apps.learners.models import Learner
        Learner.objects.create(user=other, school=self.school, training=self.training, first_name="B", last_name="C", category="B")
        r = self.buy(other, self.ip, promo_code="UNEFOIS")
        self.assertEqual(r.status_code, 400)
        self.assertIn("maximum", r.json()["promo_code"][0] if isinstance(r.json()["promo_code"], list) else r.json()["promo_code"])

    def test_abandoned_order_does_not_consume_code(self):
        self.admin_create(code="UNIQUE", max_uses=1)
        self.buy(self.lu, self.ip, promo_code="UNIQUE")                  # commande jamais payée
        SubscriptionOrder.objects.update(status="cancelled")
        Invoice.objects.all().delete()
        self.assertEqual(self.as_user(self.lu).post("/api/subscription-orders/preview/", {"plan": self.ip.id, "promo_code": "UNIQUE"},
                                                     format="json").status_code, 200)

    def test_organization_purchase_with_code(self):
        self.admin_create(code="ENTREPRISE", discount_type="amount", value="10000", audience="organization")
        r = self.as_user(self.orgadmin).post("/api/subscription-orders/", {"plan": self.op.id, "method": "cinetpay", "phone": "0707070707",
                                                                          "cohorts": [self.cohort.id], "promo_code": "entreprise"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(int(SubscriptionOrder.objects.get().amount), 80000)

    def test_other_school_code_unusable(self):
        from apps.schools.models import School
        other = School.objects.create(legal_name="Autre")
        PromoCode.objects.create(school=other, code="AILLEURS", value=50)
        self.assertEqual(self.buy(self.lu, self.ip, promo_code="AILLEURS").status_code, 400)

    def test_global_akwaba_code_valid_everywhere(self):
        PromoCode.objects.create(school=None, code="AKWABA10", value=10)
        r = self.buy(self.lu, self.ip, promo_code="akwaba10")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(int(SubscriptionOrder.objects.get().amount), 18000)
