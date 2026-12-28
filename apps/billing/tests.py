"""Recette du module de caisse (cahier des charges §22)."""
import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.billing.models import (CashMovement, CashPermission, CashRegister, CashSession, Expense, FinancialAccount, Invoice,
                                 MobileMoneyFeeRule, Payment, Receipt, RevenueCategory, FinanceSettings)
from apps.core.models import AuditLog, Notification
from apps.core.permissions import cash_can
from apps.learners.models import Learner
from apps.schools.models import School, Training


def mk_user(email, role, school):
    return User.objects.create_user(email, "Passw0rd!x", role=role, school=school, first_name=role.title(), last_name="Test")


class CashBase(TestCase):
    def setUp(self):
        self.school = School.objects.create(legal_name="École A", commercial_name="Akwaba A", phone="0700000000")
        self.other = School.objects.create(legal_name="École B")
        self.director = mk_user("dir@a.ci", "director", self.school)
        self.finance = mk_user("fin@a.ci", "finance_manager", self.school)
        self.cashier = mk_user("cai@a.ci", "cashier", self.school)
        self.cashier2 = mk_user("cai2@a.ci", "cashier", self.school)
        self.accountant = mk_user("acc@a.ci", "accountant", self.school)
        self.auditor = mk_user("aud@a.ci", "auditor", self.school)
        self.training = Training.objects.create(school=self.school, category="B", name="Permis B", price=150000)
        lu = mk_user("l@a.ci", "learner", self.school)
        lu.phone = "0711111111"
        lu.save()
        self.learner = Learner.objects.create(user=lu, school=self.school, training=self.training, first_name="Awa", last_name="Koné",
                                              category="B", phone="0711111111", email="awa@x.ci")
        self.cash_account = FinancialAccount.objects.create(school=self.school, label="Caisse principale", kind="cash")
        self.register = CashRegister.objects.create(school=self.school, name="Caisse 1", account=self.cash_account)
        self.om_account = FinancialAccount.objects.create(school=self.school, label="Orange Money", kind="mobile_money", operator="orange_money")
        self.category = RevenueCategory.objects.create(school=self.school, label="Frais de formation", tariff=150000)
        self.invoice = Invoice.objects.create(school=self.school, learner=self.learner, total=150000, title="Formation B")

    def api(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    def open_register(self, user=None, opening=20000):
        r = self.api(user or self.cashier).post("/api/cash/sessions/open/", {"register": self.register.pk, "opening_amount": opening}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return CashSession.objects.get(pk=r.json()["id"])

    def pay_cash(self, amount, user=None, invoice=None, **extra):
        return self.api(user or self.cashier).post("/api/payments/", {"invoice": (invoice or self.invoice).pk, "method": "cash", "amount": amount,
                                                                       "category": self.category.pk, **extra}, format="json")


class CashierFlowTests(CashBase):
    def test_open_register_and_cash_payment_generates_receipt_and_movement(self):
        s = self.open_register()
        self.assertEqual(s.status, "open")
        r = self.pay_cash(50000)
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual(body["status"], "confirmed")
        self.assertTrue(body["txn_ref"].startswith("TRX-"))
        self.assertEqual(body["learner_matricule"], self.learner.matricule)
        self.invoice.refresh_from_db()
        self.assertEqual((self.invoice.paid, self.invoice.status, self.invoice.balance), (50000, "partial", 100000))
        self.assertEqual(Receipt.objects.filter(payment_id=body["id"], status="valid").count(), 1)
        mv = CashMovement.objects.get(payment_id=body["id"])
        self.assertEqual((mv.direction, mv.account_id, mv.session_id, int(mv.amount)), ("in", self.cash_account.pk, s.pk, 50000))
        self.assertTrue(mv.reference.startswith("MVT-"))

    def test_cash_payment_needs_open_register(self):
        r = self.pay_cash(10000)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(Payment.objects.count(), 0)

    def test_cannot_open_two_registers_or_same_register_twice(self):
        self.open_register()
        r = self.api(self.cashier).post("/api/cash/sessions/open/", {"register": self.register.pk, "opening_amount": 0}, format="json")
        self.assertEqual(r.status_code, 400)
        r = self.api(self.cashier2).post("/api/cash/sessions/open/", {"register": self.register.pk, "opening_amount": 0}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_installments_three_payments_settle_the_invoice(self):
        self.open_register()
        for amount in (50000, 40000, 60000):
            self.assertEqual(self.pay_cash(amount).status_code, 201)
        self.invoice.refresh_from_db()
        self.assertEqual((self.invoice.paid, self.invoice.status, self.invoice.balance), (150000, "paid", 0))
        self.assertEqual(Receipt.objects.count(), 3)
        self.assertEqual(self.pay_cash(1000).status_code, 400)   # facture soldée : plus rien à payer

    def test_overpayment_refused(self):
        self.open_register()
        r = self.pay_cash(200000)
        self.assertEqual(r.status_code, 400)

    def test_cashier_sees_only_own_payments_and_sessions(self):
        self.open_register()
        self.pay_cash(10000)
        c2 = self.api(self.cashier2)
        self.assertEqual(len(c2.get("/api/payments/").json()["results"] if "results" in c2.get("/api/payments/").json() else c2.get("/api/payments/").json()), 0)
        self.assertEqual(c2.get("/api/cash/sessions/").json().get("count", 0), 0)

    def test_other_school_cannot_access(self):
        self.open_register()
        stranger = mk_user("x@b.ci", "finance_manager", self.other)
        self.assertEqual(self.api(stranger).get("/api/cash/sessions/").json().get("count", 0), 0)
        self.assertEqual(self.api(stranger).post("/api/cash/sessions/open/", {"register": self.register.pk, "opening_amount": 0}, format="json").status_code, 403)


class SessionClosingTests(CashBase):
    def test_expected_gap_and_justification(self):
        s = self.open_register(opening=20000)
        self.pay_cash(100000)
        self.pay_cash(30000)
        c = self.api(self.cashier)
        r = c.post("/api/cash/sessions/close/", {"counted_amount": 145000}, format="json")
        self.assertEqual(r.status_code, 400, r.content)          # écart de -5 000 sans justification
        r = c.post("/api/cash/sessions/close/", {"counted_amount": 145000, "gap_justification": "Erreur de rendu de monnaie"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertEqual((int(d["expected_amount"]), int(d["gap"]), d["status"]), (150000, -5000, "closed"))
        self.assertEqual(d["totals"]["cash_payments"], 130000)
        # caisse clôturée : plus aucun encaissement espèces
        self.assertEqual(self.pay_cash(1000).status_code, 400)
        # notification de l'écart au responsable financier
        self.assertTrue(Notification.objects.filter(user=self.finance, event="cash_gap").exists())
        self.assertTrue(Notification.objects.filter(user=self.director, event="cash_closed").exists())

    def test_close_without_gap_needs_no_justification(self):
        self.open_register(opening=10000)
        self.pay_cash(5000)
        r = self.api(self.cashier).post("/api/cash/sessions/close/", {"counted_amount": 15000}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(int(r.json()["gap"]), 0)

    def test_finance_manager_validates_rejects_and_reopens(self):
        s = self.open_register(opening=0)
        self.api(self.cashier).post("/api/cash/sessions/close/", {"counted_amount": 0}, format="json")
        f = self.api(self.finance)
        self.assertEqual(self.api(self.cashier).post(f"/api/cash/sessions/{s.pk}/validate/", {}, format="json").status_code, 403)
        self.assertEqual(f.post(f"/api/cash/sessions/{s.pk}/reject/", {}, format="json").status_code, 400)   # motif obligatoire
        self.assertEqual(f.post(f"/api/cash/sessions/{s.pk}/validate/", {}, format="json").status_code, 200)
        s.refresh_from_db()
        self.assertEqual(s.status, "validated")
        r = f.post(f"/api/cash/sessions/{s.pk}/reopen/", {"reason": "Oubli d'un encaissement"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        s.refresh_from_db()
        self.assertEqual((s.status, s.reopen_count), ("open", 1))
        self.assertTrue(AuditLog.objects.filter(action="reopen_cash_session").exists())

    def test_cashier_cannot_close_someone_elses_register(self):
        s = self.open_register(user=self.cashier)
        r = self.api(self.cashier2).post("/api/cash/sessions/close/", {"session": s.pk, "counted_amount": 0}, format="json")
        self.assertEqual(r.status_code, 403)


class MobileMoneyTests(CashBase):
    def setUp(self):
        super().setUp()
        MobileMoneyFeeRule.objects.create(school=self.school, method="orange_money", fee_percent=Decimal("1.5"), fixed_fee=0, account=self.om_account)

    def sign(self, body):
        return hmac.new(settings.PAYMENT_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()

    def webhook(self, ref, status="success", amount="40000"):
        body = json.dumps({"provider_ref": ref, "status": status, "amount": amount}).encode()
        return APIClient().post("/api/payments/mobile-money/webhook/", body, content_type="application/json", HTTP_X_SIGNATURE=self.sign(body))

    def initiate(self, amount=40000):
        r = self.api(self.cashier).post("/api/payments/mobile-money/initiate/", {"invoice": self.invoice.pk, "method": "orange_money", "amount": amount,
                                                                                   "phone": "0700000001"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def test_integrated_payment_confirmed_only_by_webhook_with_fee_and_net(self):
        p = self.initiate()
        self.assertEqual(p["status"], "processing")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.paid, 0)                   # RG05 : non confirmé = pas une recette
        self.assertEqual(self.webhook(p["provider_ref"]).status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual((self.invoice.paid, self.invoice.status), (40000, "partial"))
        pay = Payment.objects.get()
        self.assertEqual((int(pay.fee), int(pay.net_amount), pay.status), (600, 39400, "confirmed"))   # RG12
        mv = CashMovement.objects.get(payment=pay)
        self.assertEqual((mv.account_id, int(mv.amount), mv.session_id), (self.om_account.pk, 39400, None))   # compte distinct de la caisse
        self.assertEqual(int(self.om_account.balance), 39400)
        self.assertEqual(int(self.cash_account.balance), 0)
        self.assertTrue(Receipt.objects.filter(payment=pay).exists())

    def test_failed_payment_is_not_revenue_and_cashier_is_notified(self):
        p = self.initiate()
        self.assertEqual(self.webhook(p["provider_ref"], status="failed").status_code, 200)
        pay = Payment.objects.get()
        self.assertEqual(pay.status, "failed")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.paid, 0)
        self.assertFalse(CashMovement.objects.exists())
        self.assertTrue(Notification.objects.filter(user=self.cashier, event="payment_failed").exists())
        # un échec n'est jamais « reconfirmé » par un rejeu
        self.assertEqual(self.webhook(p["provider_ref"]).status_code, 200)
        pay.refresh_from_db()

    def test_webhook_replay_is_idempotent_and_amount_checked(self):
        p = self.initiate()
        self.assertEqual(self.webhook(p["provider_ref"], amount="1").status_code, 422)
        self.assertEqual(self.webhook(p["provider_ref"]).status_code, 200)
        self.assertEqual(self.webhook(p["provider_ref"]).status_code, 200)
        self.assertEqual(CashMovement.objects.filter(reason="payment").count(), 1)
        self.assertEqual(Receipt.objects.count(), 1)

    def test_external_payment_pending_until_verified_and_duplicate_reference_blocked(self):
        payload = {"invoice": self.invoice.pk, "method": "wave", "amount": 30000, "is_external": True, "reference": "WV-123456",
                   "payer_phone": "0700000002", "beneficiary_phone": "0500000000"}
        c = self.api(self.cashier)
        r = c.post("/api/payments/", payload, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["status"], "pending")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.paid, 0)
        # même référence : refusée, et alerte au responsable financier
        dup = c.post("/api/payments/", payload, format="json")
        self.assertEqual(dup.status_code, 400)
        self.assertIn("reference", dup.json())
        self.assertTrue(Notification.objects.filter(user=self.finance, event="momo_suspect").exists())
        # le caissier ne peut pas confirmer lui-même ; le responsable le peut après vérification
        pid = r.json()["id"]
        self.assertEqual(c.post(f"/api/payments/{pid}/confirm-external/", {}, format="json").status_code, 403)
        wave = FinancialAccount.objects.create(school=self.school, label="Wave", kind="mobile_money", operator="wave")
        ok = self.api(self.finance).post(f"/api/payments/{pid}/confirm-external/", {"note": "Relevé Wave vérifié"}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.paid, 30000)
        self.assertEqual(int(wave.balance), 30000)

    def test_external_requires_reference_and_can_be_rejected(self):
        c = self.api(self.cashier)
        self.assertEqual(c.post("/api/payments/", {"invoice": self.invoice.pk, "method": "wave", "amount": 1000, "is_external": True}, format="json").status_code, 400)
        r = c.post("/api/payments/", {"invoice": self.invoice.pk, "method": "wave", "amount": 1000, "is_external": True, "reference": "R1"}, format="json")
        pid = r.json()["id"]
        f = self.api(self.finance)
        self.assertEqual(f.post(f"/api/payments/{pid}/reject-external/", {}, format="json").status_code, 400)
        self.assertEqual(f.post(f"/api/payments/{pid}/reject-external/", {"reason": "Aucune réception"}, format="json").status_code, 200)
        self.assertEqual(Payment.objects.get(pk=pid).status, "rejected")
        # la référence d'un paiement rejeté peut être réutilisée
        self.assertEqual(c.post("/api/payments/", {"invoice": self.invoice.pk, "method": "wave", "amount": 1000, "is_external": True, "reference": "R1"},
                                format="json").status_code, 201)


class CancelRefundTests(CashBase):
    def test_cancel_requires_permission_reason_and_keeps_history(self):
        self.open_register()
        pid = self.pay_cash(50000).json()["id"]
        c = self.api(self.cashier)
        self.assertEqual(c.post(f"/api/payments/{pid}/cancel/", {"reason": "Erreur"}, format="json").status_code, 403)
        # le droit peut être accordé individuellement
        CashPermission.objects.create(user=self.cashier, overrides={"cancel_payment": True})
        self.assertTrue(cash_can(User.objects.get(pk=self.cashier.pk), "cancel_payment"))
        c = self.api(User.objects.get(pk=self.cashier.pk))
        self.assertEqual(c.post(f"/api/payments/{pid}/cancel/", {}, format="json").status_code, 400)   # motif obligatoire
        r = c.post(f"/api/payments/{pid}/cancel/", {"reason": "Saisie sur le mauvais candidat"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        p = Payment.objects.get(pk=pid)
        self.assertEqual(p.status, "cancelled")
        self.invoice.refresh_from_db()
        self.assertEqual((self.invoice.paid, self.invoice.status), (0, "issued"))
        self.assertEqual(Receipt.objects.get(payment=p).status, "cancelled")
        self.assertEqual(CashMovement.objects.filter(payment=p).count(), 2)       # écriture d'origine + écriture inverse
        self.assertEqual(int(self.cash_account.balance), 0)
        self.assertTrue(AuditLog.objects.filter(action="cancel_payment", object_id=str(pid)).exists())

    def test_confirmed_payment_cannot_be_deleted_or_edited(self):
        self.open_register()
        pid = self.pay_cash(10000).json()["id"]
        c = self.api(self.director)
        self.assertEqual(c.delete(f"/api/payments/{pid}/").status_code, 405)
        self.assertIn(c.patch(f"/api/payments/{pid}/", {"amount": 1}, format="json").status_code, (403, 405))
        with self.assertRaises(DjangoValidationError):
            CashMovement.objects.first().delete()
        mv = CashMovement.objects.first()
        mv.note = "x"
        with self.assertRaises(DjangoValidationError):
            mv.save()

    def test_refund_rules(self):
        self.open_register()
        pid = self.pay_cash(60000).json()["id"]
        c = self.api(self.accountant)
        # le comptable n'a pas le droit de demander un remboursement par défaut
        self.assertEqual(c.post(f"/api/payments/{pid}/refund/", {"amount": 1000, "reason": "x"}, format="json").status_code, 403)
        f = self.api(self.finance)
        self.assertEqual(f.post(f"/api/payments/{pid}/refund/", {"amount": 70000, "reason": "Trop"}, format="json").status_code, 400)   # > encaissé
        self.assertEqual(f.post(f"/api/payments/{pid}/refund/", {"amount": 10000}, format="json").status_code, 400)                     # motif obligatoire
        r = f.post(f"/api/payments/{pid}/refund/", {"amount": 20000, "reason": "Désistement", "account": self.cash_account.pk}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        rid = r.json()["refund"]
        # demandeur ≠ validateur
        self.assertEqual(f.post(f"/api/cash/refunds/{rid}/approve/", {}, format="json").status_code, 403)
        d = self.api(self.director)
        # le remboursement en espèces décaisse la caisse : il faut une session ouverte
        ok = d.post(f"/api/cash/refunds/{rid}/approve/", {}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        p = Payment.objects.get(pk=pid)
        self.assertEqual((p.status, int(p.refunded_amount)), ("partially_refunded", 20000))
        self.invoice.refresh_from_db()
        self.assertEqual(int(self.invoice.paid), 40000)
        self.assertEqual(CashMovement.objects.filter(refund_id=rid, direction="out").count(), 1)
        # deuxième demande : au plus 40 000 restent remboursables
        self.assertEqual(f.post(f"/api/payments/{pid}/refund/", {"amount": 40001, "reason": "Trop"}, format="json").status_code, 400)
        r2 = f.post(f"/api/payments/{pid}/refund/", {"amount": 40000, "reason": "Solde"}, format="json")
        self.assertEqual(d.post(f"/api/cash/refunds/{r2.json()['refund']}/approve/", {}, format="json").status_code, 200)
        p.refresh_from_db()
        self.assertEqual(p.status, "refunded")
        self.assertTrue(Notification.objects.filter(user=self.director, event="refund_requested").exists())

    def test_rejected_refund_requires_reason(self):
        self.open_register()
        pid = self.pay_cash(60000).json()["id"]
        rid = self.api(self.finance).post(f"/api/payments/{pid}/refund/", {"amount": 1000, "reason": "Test"}, format="json").json()["refund"]
        d = self.api(self.director)
        self.assertEqual(d.post(f"/api/cash/refunds/{rid}/reject/", {}, format="json").status_code, 400)
        self.assertEqual(d.post(f"/api/cash/refunds/{rid}/reject/", {"comment": "Hors délai"}, format="json").status_code, 200)


class ExpenseTests(CashBase):
    def make(self, amount=30000):
        r = self.api(self.cashier).post("/api/expenses/", {"label": "Carburant", "amount": amount, "date": str(timezone.localdate()),
                                                           "payee": "Station", "method": "cash"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["status"], "draft")
        return r.json()["id"]

    def test_workflow_submit_approve_pay_creates_movement(self):
        eid = self.make()
        c = self.api(self.cashier)
        self.assertEqual(c.post(f"/api/expenses/{eid}/submit/", {}, format="json").json()["status"], "submitted")
        self.assertTrue(Notification.objects.filter(user=self.finance, event="expense_submitted").exists())
        self.assertEqual(c.post(f"/api/expenses/{eid}/approve/", {}, format="json").status_code, 403)   # pas le droit de valider
        self.assertEqual(c.delete(f"/api/expenses/{eid}/").status_code, 403)                            # soumise : non supprimable
        f = self.api(self.finance)
        self.assertEqual(f.post(f"/api/expenses/{eid}/reject/", {}, format="json").status_code, 400)
        self.assertEqual(f.post(f"/api/expenses/{eid}/approve/", {}, format="json").json()["status"], "approved")
        self.assertTrue(Notification.objects.filter(user=self.cashier, event="expense_validated").exists())
        # décaissement en espèces : il faut la caisse ouverte (par celui qui décaisse)
        self.assertEqual(f.post(f"/api/expenses/{eid}/pay/", {"account": self.cash_account.pk}, format="json").status_code, 400)
        self.open_register(user=self.finance, opening=100000)
        ok = f.post(f"/api/expenses/{eid}/pay/", {"account": self.cash_account.pk}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual(ok.json()["status"], "paid")
        self.assertEqual(int(self.cash_account.balance), -30000)
        self.assertEqual(CashMovement.objects.get(expense_id=eid).direction, "out")

    def test_requester_cannot_approve_own_expense_but_threshold_auto_approves(self):
        eid = self.make(amount=5000)
        FinanceSettings.objects.create(school=self.school, expense_auto_approve_limit=10000)
        r = self.api(self.cashier).post(f"/api/expenses/{eid}/submit/", {}, format="json")
        self.assertEqual(r.json()["status"], "approved")        # sous le seuil fixé par la direction
        eid2 = self.make(amount=50000)
        self.assertEqual(self.api(self.cashier).post(f"/api/expenses/{eid2}/submit/", {}, format="json").json()["status"], "submitted")
        e = Expense.objects.get(pk=eid2)
        e.requester = self.finance
        e.save()
        self.assertEqual(self.api(self.finance).post(f"/api/expenses/{eid2}/approve/", {}, format="json").status_code, 403)

    def test_expense_cannot_be_modified_after_submission(self):
        eid = self.make()
        c = self.api(self.cashier)
        self.assertEqual(c.patch(f"/api/expenses/{eid}/", {"amount": 1}, format="json").status_code, 200)
        c.post(f"/api/expenses/{eid}/submit/", {}, format="json")
        self.assertEqual(c.patch(f"/api/expenses/{eid}/", {"amount": 2}, format="json").status_code, 403)


class TransferTests(CashBase):
    def test_transfer_is_not_revenue_and_moves_balances(self):
        self.open_register(opening=0)
        self.pay_cash(100000)
        bank = FinancialAccount.objects.create(school=self.school, label="Compte bancaire", kind="bank")
        c = self.api(self.cashier)
        r = c.post("/api/cash/transfers/", {"source": self.cash_account.pk, "destination": bank.pk, "amount": 60000, "reason": "Versement banque"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        tid = r.json()["id"]
        self.assertEqual(c.post(f"/api/cash/transfers/{tid}/validate/", {}, format="json").status_code, 403)
        f = self.api(self.finance)
        ok = f.post(f"/api/cash/transfers/{tid}/validate/", {}, format="json")
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual((int(self.cash_account.balance), int(bank.balance)), (40000, 60000))
        # RG11 : pas une nouvelle recette
        d = self.api(self.director).get("/api/cash/dashboard/").json()
        self.assertEqual(d["kpis"]["revenue_today"], 100000)
        # solde insuffisant
        t2 = c.post("/api/cash/transfers/", {"source": self.cash_account.pk, "destination": bank.pk, "amount": 999999, "reason": "Trop"}, format="json").json()["id"]
        self.assertEqual(f.post(f"/api/cash/transfers/{t2}/validate/", {}, format="json").status_code, 400)

    def test_same_account_transfer_refused(self):
        r = self.api(self.cashier).post("/api/cash/transfers/", {"source": self.cash_account.pk, "destination": self.cash_account.pk, "amount": 1, "reason": "x"}, format="json")
        self.assertEqual(r.status_code, 400)


class ReceiptTests(CashBase):
    def test_receipt_pdf_duplicata_thermal_verify_and_send(self):
        self.open_register()
        pid = self.pay_cash(25000).json()["id"]
        rec = Receipt.objects.get(payment_id=pid)
        c = self.api(self.cashier)
        first = c.get(f"/api/receipts/{rec.pk}/pdf/")
        self.assertEqual((first.status_code, first["Content-Type"]), (200, "application/pdf"))
        self.assertTrue(first.content.startswith(b"%PDF"))
        again = c.get(f"/api/receipts/{rec.pk}/pdf/")
        self.assertEqual(again.status_code, 200)
        rec.refresh_from_db()
        self.assertEqual(rec.print_count, 2)                      # la 2e impression est un DUPLICATA
        self.assertEqual(c.get(f"/api/receipts/{rec.pk}/pdf/?format=thermal&width=58").status_code, 200)
        self.assertEqual(c.get(f"/api/payments/{pid}/receipt/").status_code, 200)
        v = APIClient().get(f"/api/public/receipts/verify/{rec.verification_code}/")
        self.assertEqual((v.status_code, v.json()["valid"], v.json()["amount"]), (200, True, 25000))
        self.assertEqual(APIClient().get("/api/public/receipts/verify/nope/").status_code, 404)
        self.assertEqual(c.post(f"/api/receipts/{rec.pk}/send/", {"channel": "email"}, format="json").status_code, 200)
        self.assertIn(c.post(f"/api/receipts/{rec.pk}/", {}, format="json").status_code, (403, 405))

    def test_learner_sees_only_own_receipts(self):
        self.open_register()
        self.pay_cash(25000)
        self.assertEqual(self.api(self.learner.user).get("/api/receipts/").json()["count"], 1)
        other = mk_user("l2@a.ci", "learner", self.school)
        self.assertEqual(self.api(other).get("/api/receipts/").json()["count"], 0)

    def test_cancelled_receipt_is_flagged_on_verification(self):
        self.open_register()
        pid = self.pay_cash(25000).json()["id"]
        CashPermission.objects.create(user=self.cashier, overrides={"cancel_payment": True})
        cashier = User.objects.get(pk=self.cashier.pk)
        self.assertEqual(self.api(cashier).post(f"/api/payments/{pid}/cancel/", {"reason": "Erreur"}, format="json").status_code, 200)
        rec = Receipt.objects.get(payment_id=pid)
        v = APIClient().get(f"/api/public/receipts/verify/{rec.verification_code}/").json()
        self.assertEqual((v["valid"], v["status"]), (False, "cancelled"))
        self.assertEqual(self.api(cashier).get(f"/api/receipts/{rec.pk}/pdf/").status_code, 200)   # reçu ANNULÉ réimprimable


class ReportsTests(CashBase):
    def setUp(self):
        super().setUp()
        self.open_register(opening=0)
        self.pay_cash(70000)
        self.pay_cash(30000)

    def test_dashboard_kpis_and_charts(self):
        d = self.api(self.director).get("/api/cash/dashboard/").json()
        k = d["kpis"]
        self.assertEqual((k["revenue_today"], k["revenue_month"], k["revenue_year"], k["cash_collected"], k["mobile_collected"]), (100000, 100000, 100000, 100000, 0))
        self.assertEqual((k["payments_count"], k["unpaid_total"], k["cash_balance"]), (2, 50000, 100000))
        self.assertEqual(len(d["charts"]["revenue_12m"]), 12)
        self.assertEqual(d["charts"]["revenue_12m"][-1]["total"], 100000)
        self.assertEqual(d["charts"]["by_cashier"][0]["total"], 100000)
        self.assertEqual(d["charts"]["by_category"][0]["label"], "Frais de formation")
        # filtres
        f = self.api(self.director).get(f"/api/cash/dashboard/?cashier={self.cashier2.pk}").json()
        self.assertEqual(f["kpis"]["revenue_month"], 0)
        self.assertEqual(self.api(self.director).get("/api/cash/dashboard/?method=wave").json()["kpis"]["revenue_year"], 0)

    def test_revenue_reports_and_exports(self):
        c = self.api(self.accountant)
        j = c.get("/api/reports/revenue/").json()
        self.assertEqual(len(j["rows"]), 2)
        self.assertEqual(j["totals"]["Montant"], 100000)
        for by in ("day", "month", "cashier", "candidate", "service", "method"):
            r = c.get(f"/api/reports/revenue/?by={by}")
            self.assertEqual(r.status_code, 200, (by, r.content))
        self.assertEqual(c.get("/api/reports/revenue/?by=unknown").status_code, 400)
        for fmt, ctype in (("csv", "text/csv"), ("xlsx", "spreadsheetml"), ("pdf", "application/pdf")):
            r = c.get(f"/api/reports/revenue/?format={fmt}")
            self.assertEqual(r.status_code, 200, (fmt, r.content[:200]))
            self.assertIn(ctype, r["Content-Type"])
        # un caissier n'a ni rapports ni exports
        self.assertEqual(self.api(self.cashier).get("/api/reports/revenue/").status_code, 403)
        CashPermission.objects.create(user=self.cashier, overrides={"view_reports": True})
        cashier = User.objects.get(pk=self.cashier.pk)
        self.assertEqual(self.api(cashier).get("/api/reports/revenue/?format=csv").status_code, 403)   # export non autorisé
        self.assertTrue(AuditLog.objects.filter(action="export_report").exists())

    def test_other_reports(self):
        c = self.api(self.director)
        self.assertEqual(c.get("/api/reports/cash-flow/?kind=accounts").json()["totals"]["Solde théorique"], 100000)
        for kind in ("movements", "transfers", "refunds", "sessions", "gaps"):
            self.assertEqual(c.get(f"/api/reports/cash-flow/?kind={kind}").status_code, 200, kind)
        self.assertEqual(c.get("/api/reports/expenses/").status_code, 200)
        self.assertEqual(c.get("/api/reports/expenses/?by=category").status_code, 200)

    def test_unpaid_list_aging_and_reminders(self):
        Invoice.objects.filter(pk=self.invoice.pk).update(due_date=timezone.localdate() - timedelta(days=10))
        c = self.api(self.director)
        u = c.get("/api/invoices/unpaid/").json()
        self.assertEqual(len(u["rows"]), 1)
        self.assertEqual((u["rows"][0][6], u["rows"][0][9], u["rows"][0][10]), (50000, "Oui", "Partiellement payée"))
        self.assertEqual(c.get("/api/invoices/unpaid/?kind=unpaid").json()["rows"], [])
        self.assertEqual(c.get("/api/invoices/unpaid/?format=xlsx").status_code, 200)
        inv = c.get(f"/api/invoices/{self.invoice.pk}/").json()
        self.assertEqual((inv["display_status"], inv["is_overdue"]), ("overdue", True))
        r = c.post(f"/api/invoices/{self.invoice.pk}/remind/", {"channels": ["inapp"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(len(c.get(f"/api/invoices/{self.invoice.pk}/reminders/").json()), 1)
        self.assertTrue(Notification.objects.filter(user=self.learner.user, event="payment_reminder").exists())
        self.assertEqual(self.api(self.learner.user).get("/api/invoices/unpaid/").status_code, 403)

    def test_paid_invoice_is_no_longer_unpaid(self):
        self.pay_cash(50000)
        self.assertEqual(self.api(self.director).get("/api/invoices/unpaid/").json()["rows"], [])


class PermissionTests(CashBase):
    def test_default_and_individual_permissions(self):
        self.assertTrue(cash_can(self.cashier, "create_payment"))
        self.assertFalse(cash_can(self.cashier, "cancel_payment"))
        self.assertFalse(cash_can(self.accountant, "create_payment"))
        self.assertTrue(cash_can(self.auditor, "export"))
        self.assertTrue(cash_can(self.finance, "validate_expense"))
        # l'administration peut retirer un droit à un caissier
        r = self.api(self.director).put("/api/cash/permissions/", {"user": self.cashier.pk, "overrides": {"create_payment": False, "export": True}}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        cashier = User.objects.get(pk=self.cashier.pk)
        self.assertFalse(cash_can(cashier, "create_payment"))
        self.assertTrue(cash_can(cashier, "export"))
        self.open_register(user=self.cashier2)
        self.assertEqual(self.api(cashier).post("/api/payments/", {"invoice": self.invoice.pk, "method": "cash", "amount": 1000}, format="json").status_code, 403)
        # seuls les responsables gèrent ces droits
        self.assertEqual(self.api(self.cashier).put("/api/cash/permissions/", {"user": self.cashier.pk, "overrides": {}}, format="json").status_code, 403)
        listing = self.api(self.director).get("/api/cash/permissions/").json()
        self.assertEqual(len(listing["permissions"]), 13)

    def test_auditor_is_read_only(self):
        a = self.api(self.auditor)
        self.assertEqual(a.get("/api/cash/movements/").status_code, 200)
        self.assertEqual(a.get("/api/cash/accounts/").status_code, 200)
        self.assertEqual(a.post("/api/cash/accounts/", {"label": "X", "kind": "bank"}, format="json").status_code, 403)
        self.assertEqual(a.post("/api/cash/sessions/open/", {"register": self.register.pk}, format="json").status_code, 403)
        self.assertEqual(a.get("/api/audit-logs/").status_code, 200)

    def test_me_exposes_cash_permissions(self):
        d = self.api(self.cashier).get("/api/auth/me/").json()
        self.assertTrue(d["cash_permissions"]["create_payment"])
        self.assertFalse(d["cash_permissions"]["cancel_payment"])

    def test_every_financial_action_is_audited(self):
        self.open_register()
        self.pay_cash(10000)
        actions = set(AuditLog.objects.values_list("action", flat=True))
        self.assertTrue({"open_cash_session", "create"} <= actions)
        log = AuditLog.objects.filter(action="create", model="billing.Payment").first()
        self.assertEqual(log.user_id, self.cashier.pk)
        self.assertEqual(log.new_value["amount"], "10000")


class AccountsTests(CashBase):
    def test_accounts_balances_are_separated(self):
        self.open_register(opening=0)
        self.pay_cash(10000)
        r = self.api(self.director).get("/api/cash/accounts/").json()
        rows = {a["label"]: a for a in r["results"]}
        self.assertEqual(int(rows["Caisse principale"]["balance"]), 10000)
        self.assertEqual(int(rows["Orange Money"]["balance"]), 0)

    def test_register_creation_creates_cash_account(self):
        r = self.api(self.director).post("/api/cash/registers/", {"name": "Caisse secondaire"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(FinancialAccount.objects.get(pk=r.json()["account"]).kind, "cash")

    def test_categories_are_configurable(self):
        c = self.api(self.director)
        r = c.post("/api/cash/revenue-categories/", {"label": "Frais d'examen", "tariff": 25000, "accounting_code": "706"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(c.patch(f"/api/cash/revenue-categories/{r.json()['id']}/", {"is_active": False}, format="json").status_code, 200)
        self.assertEqual(c.delete(f"/api/cash/revenue-categories/{r.json()['id']}/").status_code, 405)
        self.assertEqual(c.post("/api/cash/expense-categories/", {"label": "Carburant"}, format="json").status_code, 201)


class DiscountTests(CashBase):
    def test_discount_rules_installments_and_audit(self):
        from apps.billing.services import make_installments
        make_installments(self.invoice, 3, timezone.localdate())
        self.open_register()
        self.pay_cash(50000)                                     # 1re échéance réglée
        cashier, finance = self.api(self.cashier), self.api(self.finance)
        url = f"/api/invoices/{self.invoice.pk}/discount/"
        self.assertEqual(cashier.post(url, {"amount": 1000, "reason": "x"}, format="json").status_code, 403)
        self.assertEqual(finance.post(url, {"amount": 1000}, format="json").status_code, 400)                  # motif obligatoire
        self.assertEqual(finance.post(url, {"amount": 200000, "reason": "Trop"}, format="json").status_code, 400)   # > reste dû
        r = finance.post(url, {"amount": 30000, "reason": "Geste commercial"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.invoice.refresh_from_db()
        self.assertEqual((int(self.invoice.total), int(self.invoice.discount_amount), int(self.invoice.balance)), (120000, 30000, 70000))
        self.assertEqual([int(i.amount) for i in self.invoice.installments.order_by("number")], [50000, 50000, 20000])
        log = AuditLog.objects.get(action="invoice_discount")
        self.assertEqual((log.old_value["total"], log.new_value["total"]), ("150000", "120000"))
        self.assertEqual(finance.post(url, {"amount": 70000, "reason": "Solde"}, format="json").status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, "paid")
        self.assertEqual(finance.post(url, {"amount": 1, "reason": "x"}, format="json").status_code, 400)       # déjà soldée


class ContactFormTests(CashBase):
    def test_public_contact_message_is_stored_and_staff_notified(self):
        from apps.core.models import ContactMessage
        c = APIClient()
        r = c.post("/api/public/contact/", {"name": "Awa K", "email": "awa@x.ci", "subject": "Tarifs", "message": "Bonjour, quels sont vos tarifs du permis B ?"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        m = ContactMessage.objects.get()
        self.assertEqual((m.name, m.source, m.is_handled, m.school_id), ("Awa K", "web", False, self.school.pk))
        self.assertTrue(Notification.objects.filter(user=self.director, event="contact_message").exists())

    def test_validation_and_honeypot(self):
        from apps.core.models import ContactMessage
        c = APIClient()
        self.assertEqual(c.post("/api/public/contact/", {"name": "A", "message": "Un message assez long ici"}, format="json").status_code, 400)   # ni e-mail ni téléphone
        self.assertEqual(c.post("/api/public/contact/", {"name": "A", "phone": "0700", "message": "court"}, format="json").status_code, 400)
        self.assertEqual(c.post("/api/public/contact/", {"name": "Bot", "phone": "0700", "message": "Message de robot assez long", "website": "http://spam"}, format="json").status_code, 201)
        self.assertEqual(ContactMessage.objects.count(), 0)    # robot : rien enregistré

    def test_staff_list_and_mark_handled_scoped_to_school(self):
        from apps.core.models import ContactMessage
        m = ContactMessage.objects.create(school=self.school, name="X", phone="0700", message="Message de test assez long")
        sec = mk_user("sec@a.ci", "secretary", self.school)
        self.assertEqual(self.api(sec).get("/api/contact-messages/").json()["count"], 1)
        self.assertEqual(self.api(sec).patch(f"/api/contact-messages/{m.pk}/", {"is_handled": True, "name": "Hack"}, format="json").status_code, 200)
        m.refresh_from_db()
        self.assertEqual((m.is_handled, m.name), (True, "X"))   # seul « traité » est modifiable
        stranger = mk_user("s2@b.ci", "secretary", self.other)
        self.assertEqual(self.api(stranger).get("/api/contact-messages/").json()["count"], 0)
        self.assertEqual(self.api(self.learner.user).get("/api/contact-messages/").status_code, 403)


class StoreRulesTests(CashBase):
    """Règles des stores : facture d'abonnement repérable par l'app mobile ; lien de paiement uniquement hors application."""

    def test_invoice_flags_subscription(self):
        from apps.schools.models import Plan
        from apps.subscriptions.models import SubscriptionOrder
        plan = Plan.objects.create(audience="individual", school=self.school, name="Permis B annuel", price=50000)
        sub_inv = Invoice.objects.create(school=self.school, learner=self.learner, total=50000, title="Abonnement")
        SubscriptionOrder.objects.create(school=self.school, audience="individual", plan=plan, learner=self.learner,
                                         amount=50000, invoice=sub_inv)
        rows = self.api(self.learner.user).get("/api/invoices/").json()
        rows = rows.get("results", rows)
        flags = {r["id"]: r["is_subscription"] for r in rows}
        self.assertTrue(flags[sub_inv.pk])
        self.assertFalse(flags[self.invoice.pk])     # facture de formation : payable dans l'application

    def test_installment_reminder_link_only_outside_app(self):
        from apps.billing.services import make_installments, send_installment_reminders
        today = timezone.localdate()
        make_installments(self.invoice, 3, today - timedelta(days=2))
        self.assertGreaterEqual(send_installment_reminders(today), 1)
        notes = Notification.objects.filter(user=self.learner.user)
        self.assertEqual({n.event for n in notes}, {"installment_late"})
        link = f"{settings.PUBLIC_WEB_URL.rstrip('/')}/my-subscription"
        inapp = notes.filter(channel="inapp")
        self.assertTrue(inapp.exists())
        self.assertFalse(any(link in n.message for n in inapp))
        outside = notes.exclude(channel__in=("inapp", "push"))
        self.assertEqual(set(outside.values_list("channel", flat=True)), {"sms", "whatsapp", "email"})
        self.assertTrue(all(link in n.message for n in outside))
        self.assertFalse(any(link in n.message for n in notes.filter(channel="push")))   # push : jamais de lien

    def test_upcoming_installment_uses_admin_event_name(self):
        from apps.billing.services import make_installments, send_installment_reminders
        today = timezone.localdate()
        make_installments(self.invoice, 2, today + timedelta(days=2))
        send_installment_reminders(today)
        self.assertEqual(set(Notification.objects.filter(user=self.learner.user).values_list("event", flat=True)),
                         {"installment_due_soon"})


class GroupedReminderTests(CashBase):
    """Relance groupée du secrétariat : un e-mail personnalisé par apprenant, factures regroupées, historique tenu."""

    def setUp(self):
        super().setUp()
        self.secretary = mk_user("sec@a.ci", "secretary", self.school)
        self.inv2 = Invoice.objects.create(school=self.school, learner=self.learner, total=20000, title="Recyclage")
        lu = mk_user("b@a.ci", "learner", self.school)
        self.learner2 = Learner.objects.create(user=lu, school=self.school, training=self.training, first_name="Yao", last_name="Kouassi",
                                               category="B", phone="0722222222", email="b@a.ci")
        self.inv3 = Invoice.objects.create(school=self.school, learner=self.learner2, total=90000, title="Formation B")
        self.paid = Invoice.objects.create(school=self.school, learner=self.learner2, total=0, title="Soldée")

    def test_one_email_per_learner_with_all_invoices(self):
        from django.core import mail
        from apps.billing.models import ReminderLog
        from apps.billing.services import make_installments
        make_installments(self.invoice, 3, timezone.localdate())
        numbers = [self.invoice.number, self.inv2.number, self.inv3.number, self.paid.number]
        r = self.api(self.secretary).post("/api/invoices/remind-bulk/", {"numbers": numbers, "channels": ["email", "inapp"],
                                                                         "message": "Examen le 15 janvier."}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["learners"], r.json()["invoices"]), (2, 3))
        self.assertEqual(len(mail.outbox), 2)
        awa = next(m for m in mail.outbox if m.to == [self.learner.user.email])
        self.assertIn(self.invoice.number, awa.body)
        self.assertIn(self.inv2.number, awa.body)
        self.assertNotIn(self.inv3.number, awa.body)            # chacun ne voit que ses propres factures
        self.assertIn("170000 FCFA", awa.body)
        self.assertIn("prochaine échéance", awa.body)
        self.assertIn("Examen le 15 janvier.", awa.body)
        link = f"{settings.PUBLIC_WEB_URL.rstrip('/')}/my-subscription"
        self.assertIn(link, awa.body)
        inapp = Notification.objects.filter(user=self.learner.user, channel="inapp")
        self.assertTrue(inapp.exists())
        self.assertFalse(any(link in n.message for n in inapp))  # pas de lien de paiement dans l'application
        self.assertEqual(ReminderLog.objects.filter(invoice__in=[self.invoice, self.inv2, self.inv3]).count(), 3)

    def test_learner_without_email_is_reported(self):
        from django.core import mail
        self.learner2.user.email = ""
        User.objects.filter(pk=self.learner2.user.pk).update(email="")
        r = self.api(self.secretary).post("/api/invoices/remind-bulk/", {"numbers": [self.inv3.number]}, format="json")
        self.assertEqual(r.json()["learners"], 0)
        self.assertEqual(len(r.json()["skipped"]), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_learner_cannot_bulk_remind(self):
        r = self.api(self.learner.user).post("/api/invoices/remind-bulk/", {"numbers": [self.invoice.number]}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_other_school_invoices_ignored(self):
        foreign_user = mk_user("x@b.ci", "learner", self.other)
        foreign = Learner.objects.create(user=foreign_user, school=self.other, first_name="X", last_name="Y", category="B")
        inv = Invoice.objects.create(school=self.other, learner=foreign, total=1000, title="B")
        r = self.api(self.secretary).post("/api/invoices/remind-bulk/", {"numbers": [inv.number]}, format="json")
        self.assertEqual(r.json()["learners"], 0)
