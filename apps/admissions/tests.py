from django.test import override_settings
from rest_framework.test import APIClient

from apps.admissions.models import IndividualQuote, OfferCategoryPrice, PermitBundle, PermitCandidate
from apps.billing.models import Invoice
from apps.core.tests import Base, make_user
from apps.organizations.models import Organization
from apps.schools.models import Plan


@override_settings(DEBUG=True, CINETPAY_MOCK=True)
class OfferCategoryPriceTests(Base):
    """Grille tarifaire des particuliers par catégorie : admin -> devis -> estimation web/mobile -> paiement."""

    def setUp(self):
        super().setUp()
        for offer, cats, price in [("new_license", "A", 70000), ("new_license", "B", 150000), ("new_license", "AB", 200000),
                                   ("new_license", "C", 250000), ("extension", "C", 120000)]:
            OfferCategoryPrice.objects.create(school=self.school, offer=offer, categories=cats, price=price)
        self.public = APIClient()

    def estimate(self, offer, cats):
        return self.public.get(f"/api/public/quote-estimate/?school={self.school.id}&offer={offer}&categories={cats}").json()

    def test_estimate_exact_combo_then_sum_then_unknown(self):
        self.assertEqual(int(self.estimate("new_license", "B,A")["price"]), 200000)   # combinaison AB tarifée
        self.assertEqual(int(self.estimate("new_license", "B,C")["price"]), 400000)   # pas de BC : B + C
        self.assertIsNone(self.estimate("new_license", "B,D")["price"])               # D sans tarif : sur devis
        self.assertEqual(int(self.estimate("extension", "C")["price"]), 120000)
        self.assertIsNone(self.estimate("theory_refresh", "B")["price"])

    def test_admin_crud_normalizes_and_rejects_duplicates(self):
        d = self.as_user(self.director)
        r = d.post("/api/offer-category-prices/", {"offer": "new_license", "categories": "e,d", "price": 300000}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["categories"], "DE")
        self.assertEqual(d.post("/api/offer-category-prices/", {"offer": "new_license", "categories": "ED", "price": 1}, format="json").status_code, 400)
        self.assertEqual(d.post("/api/offer-category-prices/", {"offer": "new_license", "categories": "BX", "price": 1}, format="json").status_code, 400)
        self.assertEqual(self.as_user(self.secretary).post("/api/offer-category-prices/", {"offer": "extension", "categories": "D", "price": 1}, format="json").status_code, 403)

    def test_quote_priced_from_grid_on_submission_and_correction(self):
        lc = self.as_user(self.lu)
        r = lc.post("/api/my-quotes/", {"offer": "new_license", "categories_requested": ["A", "B"], "id_document_no": "CI777",
                                        "birth_date": "1990-01-01"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        q = IndividualQuote.objects.get(pk=r.json()["id"])
        self.assertEqual(int(q.base_price), 200000)
        q.status = "correction_requested"
        q.save()
        r = lc.post(f"/api/my-quotes/{q.id}/resubmit/", {"categories_requested": ["B"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        q.refresh_from_db()
        self.assertEqual(int(q.base_price), 150000)

    def _quote(self, **kw):
        return IndividualQuote.objects.create(school=self.school, offer="new_license", learner=self.learner, last_name="K",
                                              first_name="Awa", categories_requested=["B"], status="approved", **kw)

    def _subscribe(self, plan):
        lc = self.as_user(self.lu)
        r = lc.post("/api/subscription-orders/", {"plan": plan.id, "method": "cinetpay", "phone": "0707070707"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return lc, r.json()["order"]

    def test_learner_pays_quote_balance_not_flat_plan_price(self):
        plan = Plan.objects.create(audience="individual", school=self.school, name="Nouveau permis", price=15000,
                                   billing_cycle="yearly", linked_offer="new_license")
        q = self._quote(base_price=150000, negotiated_price=140000, paid_amount=40000)
        lc = self.as_user(self.lu)
        rows = {p["id"]: p for p in lc.get("/api/subscriptions/me/").json()["plans"]}
        self.assertEqual(int(rows[plan.id]["price_for_you"]), 100000)
        lc, order = self._subscribe(plan)
        self.assertEqual(int(float(order["amount"])), 100000)
        lc.post(f"/api/subscription-orders/{order['id']}/mock-confirm/", {"success": True}, format="json")
        q.refresh_from_db()
        self.assertEqual(int(q.paid_amount), 140000)
        self.assertEqual(int(Invoice.objects.get(learner=self.learner).total), 100000)

    def test_paid_subscription_accepts_quote_and_unblocks_new_request(self):
        plan = Plan.objects.create(audience="individual", school=self.school, name="Nouveau permis", price=15000,
                                   billing_cycle="yearly", linked_offer="new_license")
        q = self._quote(base_price=150000, id_document_no="CI555")
        lc = self.as_user(self.lu)
        # demande « Recevable » = en cours : une nouvelle demande avec la même pièce est refusée
        r = lc.post("/api/my-quotes/", {"offer": "theory_refresh", "id_document_no": "CI555", "license_no": "P1"}, format="json")
        self.assertEqual(r.status_code, 400)
        lc, order = self._subscribe(plan)
        lc.post(f"/api/subscription-orders/{order['id']}/mock-confirm/", {"success": True}, format="json")
        q.refresh_from_db()
        self.assertEqual(q.status, "accepted")
        r = lc.post("/api/my-quotes/", {"offer": "theory_refresh", "id_document_no": "CI555", "license_no": "P1"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        # abonnement en cours : exposé pour que le web/mobile désactivent l'achat
        me = lc.get("/api/subscriptions/me/").json()
        self.assertEqual(me["blocking"]["source"], "individual")
        self.assertEqual(me["blocking"]["plan_name"], "Nouveau permis")

    def test_org_cohort_subscription_reported_as_blocking(self):
        from datetime import timedelta
        from apps.organizations.models import Cohort
        from apps.subscriptions.models import OrganizationSubscription
        from django.utils import timezone
        org = Organization.objects.create(school=self.school, name="CAFOP")
        cohort = Cohort.objects.create(school=self.school, organization=org, training=self.training, name="C1")
        self.learner.cohort = cohort
        self.learner.save()
        oplan = Plan.objects.create(audience="organization", name="Équipe", price=1, billing_cycle="yearly")
        t = timezone.localdate()
        sub = OrganizationSubscription.objects.create(school=self.school, organization=org, plan=oplan, start_date=t,
                                                      end_date=t + timedelta(days=30), status="active")
        sub.cohorts.set([cohort])
        me = self.as_user(self.lu).get("/api/subscriptions/me/").json()
        self.assertEqual((me["blocking"]["source"], me["blocking"]["organization_name"]), ("organization", "CAFOP"))

    def test_quote_without_price_falls_back_to_plan_price(self):
        plan = Plan.objects.create(audience="individual", school=self.school, name="Nouveau permis", price=15000,
                                   billing_cycle="yearly", linked_offer="new_license")
        self._quote()   # sur devis, tarif pas encore fixé
        _, order = self._subscribe(plan)
        self.assertEqual(int(float(order["amount"])), 15000)


class PermitBundleTests(Base):
    """Tarifs des candidatures groupées (CAFOP…) gérés depuis l'admin et servis au web/mobile."""

    def setUp(self):
        super().setUp()
        self.org = Organization.objects.create(school=self.school, name="CAFOP Bouaké")
        self.org2 = Organization.objects.create(school=self.school, name="CAFOP Daloa")
        self.public = APIClient()

    def bundles(self, org):
        r = self.public.get(f"/api/public/permit-bundles/?organization={org.id}")
        self.assertEqual(r.status_code, 200)
        return {b["code"]: int(b["price"]) for b in r.json()}

    def apply(self, org, code):
        return self.public.post("/api/public/permit-candidates/", {
            "organization": org.id, "category_bundle": code, "last_name": "KONE", "first_name": "Awa", "contact": "0700000000"})

    def test_defaults_created_and_served(self):
        self.assertEqual(self.bundles(self.org), {"A": 70000, "B": 70000, "AB": 75000, "BCDE": 80000, "ABCDE": 80000})

    def test_admin_price_change_applies_to_web_mobile_and_new_candidates(self):
        PermitBundle.ensure_defaults(self.school.id)
        default_b = PermitBundle.objects.get(school=self.school, organization=None, code="B")
        r = self.as_user(self.director).patch(f"/api/permit-bundles/{default_b.id}/", {"price": 90000}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.bundles(self.org)["B"], 90000)
        self.assertEqual(self.apply(self.org, "B").status_code, 201)
        self.assertEqual(int(PermitCandidate.objects.get().price), 90000)

    def test_org_specific_price_overrides_default_for_that_org_only(self):
        r = self.as_user(self.director).post("/api/permit-bundles/", {
            "organization": self.org.id, "code": "AB", "price": 60000, "description": "Tarif négocié"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.bundles(self.org)["AB"], 60000)
        self.assertEqual(self.bundles(self.org2)["AB"], 75000)
        dup = self.as_user(self.director).post("/api/permit-bundles/", {"organization": self.org.id, "code": "AB", "price": 1}, format="json")
        self.assertEqual(dup.status_code, 400)

    def test_inactive_bundle_hidden_and_refused(self):
        PermitBundle.ensure_defaults(self.school.id)
        PermitBundle.objects.filter(school=self.school, code="ABCDE").update(is_active=False)
        self.assertNotIn("ABCDE", self.bundles(self.org))
        self.assertEqual(self.apply(self.org, "ABCDE").status_code, 400)

    def test_price_frozen_after_submission(self):
        self.assertEqual(self.apply(self.org, "A").status_code, 201)
        PermitBundle.objects.filter(school=self.school, code="A").update(price=99000)
        self.assertEqual(int(PermitCandidate.objects.get().price), 70000)

    def test_secretary_read_only_and_other_school_isolated(self):
        self.assertEqual(self.as_user(self.secretary).get("/api/permit-bundles/").status_code, 200)
        self.assertEqual(self.as_user(self.secretary).post("/api/permit-bundles/", {"code": "A", "price": 1}, format="json").status_code, 403)
        other_dir = make_user("dir@b.ci", "director", self.other)
        r = self.as_user(other_dir).post("/api/permit-bundles/", {"organization": self.org.id, "code": "A", "price": 1}, format="json")
        self.assertEqual(r.status_code, 400)
