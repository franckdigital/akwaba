from rest_framework.test import APIClient

from apps.admissions.models import PermitBundle, PermitCandidate
from apps.core.tests import Base, make_user
from apps.organizations.models import Organization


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
