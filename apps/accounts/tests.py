"""Suppression de compte par son titulaire (exigence Apple 5.1.1(v) / Google Play)."""
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.billing.models import Invoice
from apps.core.models import AuditLog, Notification
from apps.learners.models import Learner, LearnerDocument
from apps.practice.models import Instructor
from apps.schools.models import School


class DeleteAccountTests(TestCase):
    def setUp(self):
        cache.clear()   # limites de débit partagées entre tests
        self.addCleanup(cache.clear)
        self.school = School.objects.create(legal_name="École A", commercial_name="Akwaba A", phone="0700000000")
        self.user = User.objects.create_user("awa@x.ci", "Passw0rd!x", role="learner", school=self.school,
                                             first_name="Awa", last_name="Koné", phone="0711111111")
        self.learner = Learner.objects.create(user=self.user, school=self.school, first_name="Awa", last_name="Koné", phone="0711111111",
                                              email="awa@x.ci", id_document_no="CI123456", birth_date=timezone.localdate())
        self.client = APIClient()
        self.session = self.client.post("/api/auth/login/", {"identifier": "awa@x.ci", "password": "Passw0rd!x"}, format="json").json()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.session['access']}")

    def delete(self, password="Passw0rd!x"):
        return self.client.post("/api/auth/delete-account/", {"password": password}, format="json")

    def test_wrong_password_changes_nothing(self):
        self.assertEqual(self.delete("mauvais").status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_personal_data_is_erased_and_access_closed(self):
        Notification.objects.create(user=self.user, title="x", message="y")
        doc = LearnerDocument.objects.create(learner=self.learner, doc_type="cni", file=ContentFile(b"x", name="cni-test.pdf"))
        storage, path = doc.file.storage, doc.file.name
        with self.captureOnCommitCallbacks(execute=True):
            r = self.delete()
        self.assertEqual(r.status_code, 200, r.content)
        self.user.refresh_from_db()
        self.learner.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertEqual((self.user.first_name, self.user.phone, self.user.phone_norm), ("", "", ""))
        self.assertNotIn("awa", self.user.email)
        for f in ("phone", "email", "id_document_no", "id_document_hash", "first_name"):
            self.assertEqual(getattr(self.learner, f), "", f)
        self.assertNotIn("CI123456", self.learner.matricule)
        self.assertIsNone(self.learner.birth_date)
        self.assertFalse(storage.exists(path))
        self.assertFalse(Notification.objects.filter(user=self.user).exists())
        self.assertFalse(AuditLog.objects.filter(user_label__icontains="Awa").exists())
        # plus aucun accès : ni jeton en cours, ni renouvellement, ni reconnexion
        self.assertEqual(self.client.get("/api/auth/me/").status_code, 401)
        c = APIClient()
        self.assertEqual(c.post("/api/auth/refresh/", {"refresh": self.session["refresh"]}, format="json").status_code, 401)
        self.assertEqual(c.post("/api/auth/login/", {"identifier": "awa@x.ci", "password": "Passw0rd!x"}, format="json").status_code, 401)

    def test_same_person_can_register_again(self):
        self.delete()
        User.objects.create_user("awa@x.ci", "Passw0rd!x", role="learner", school=self.school)
        Learner.objects.create(school=self.school, first_name="Awa", last_name="Koné", id_document_no="CI123456")

    def test_name_is_kept_when_invoices_exist(self):
        inv = Invoice.objects.create(school=self.school, learner=self.learner, total=1000, title="Formation B")
        self.assertEqual(self.delete().status_code, 200)
        inv.refresh_from_db()
        self.assertEqual((inv.learner.last_name, inv.learner.phone), ("Koné", ""))

    def test_instructor_allowed_staff_refused(self):
        for role, code in (("instructor", 200), ("director", 403)):
            u = User.objects.create_user(f"{role}@x.ci", "Passw0rd!x", role=role, school=self.school)
            if role == "instructor":
                Instructor.objects.create(user=u, school=self.school, first_name="M", last_name="N", phone="07")
            c = APIClient()
            c.force_authenticate(u)
            self.assertEqual(c.post("/api/auth/delete-account/", {"password": "Passw0rd!x"}, format="json").status_code, code)
            u.refresh_from_db()
            self.assertEqual(u.is_active, code == 403)
