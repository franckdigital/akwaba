"""Logique métier du module de caisse : sessions, mouvements, frais Mobile Money, reçus, annulations,
remboursements, dépenses, transferts. Aucune suppression : toute correction passe par une écriture inverse."""
import secrets
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core import push
from apps.core.notify import notify
from apps.core.permissions import (ACCOUNTANT, AKWABA_ADMIN, DIRECTOR, FINANCE_MANAGER, cash_can)

from .models import (CashMovement, CashRegister, CashSession, Expense, FinanceSettings, FinancialAccount, Invoice,
                     MobileMoneyFeeRule, Payment, Receipt, Refund, Transfer, MOBILE_MONEY)

ELECTRONIC = set(MOBILE_MONEY) | {"cinetpay"}


# --------------------------------------------------------------------------- utilitaires
def finance_recipients(school_id, roles=(FINANCE_MANAGER, DIRECTOR)):
    from apps.accounts.models import User
    return User.objects.filter(school_id=school_id, role__in=roles, is_active=True)


def notify_roles(school_id, event, title, message, roles=(FINANCE_MANAGER, DIRECTOR), exclude=None):
    for u in finance_recipients(school_id, roles):
        if exclude is not None and u.pk == exclude.pk:
            continue
        notify(u, event, title, message)


def settings_for(school):
    obj, _ = FinanceSettings.objects.get_or_create(school=school)
    return obj


def registers_required(school):
    return CashRegister.objects.filter(school=school, is_active=True).exists()


def open_session_for(user, school=None):
    qs = CashSession.objects.filter(cashier=user, status="open")
    if school is not None:
        qs = qs.filter(school=school)
    return qs.select_related("register__account").first()


def record_movement(*, school, account, direction, reason, amount, user=None, session=None, note="", **links):
    amount = Decimal(amount)
    if amount <= 0:
        raise ValidationError({"amount": "Montant invalide."})
    if session is not None and session.status != "open":
        raise ValidationError({"session": "Cette caisse est clôturée : aucune nouvelle opération n'est acceptée."})
    return CashMovement.objects.create(school=school, account=account, session=session, direction=direction, reason=reason,
                                       amount=amount, note=note[:255], created_by=user, **links)


# --------------------------------------------------------------------------- frais / compte / confirmation
def fee_rule_for(payment):
    return MobileMoneyFeeRule.objects.filter(school=payment.school, method=payment.method, is_active=True).select_related("account").first()


def resolve_account(payment):
    if payment.account_id:
        return payment.account
    if payment.method == "cash":
        if payment.session_id:
            return payment.session.register.account
        reg = CashRegister.objects.filter(school=payment.school, is_active=True).select_related("account").first()
        return reg.account if reg else None
    if payment.method in ELECTRONIC:
        rule = fee_rule_for(payment)
        if rule and rule.account_id:
            return rule.account
        return FinancialAccount.objects.filter(school=payment.school, kind="mobile_money", is_active=True,
                                               operator=payment.method).first()
    return None


def prepare_confirmation(payment):
    """Calcule frais, montant net et compte crédité avant l'enregistrement du paiement confirmé (RG12)."""
    payment.fee = Decimal(0)
    if payment.method in ELECTRONIC:
        rule = fee_rule_for(payment)
        if rule:
            payment.fee = min(rule.compute(payment.amount), payment.amount)
    payment.net_amount = payment.amount - payment.fee
    acct = resolve_account(payment)
    if acct is not None and not payment.account_id:
        payment.account = acct


def finalize_confirmation(payment, actor=None):
    """Après confirmation : mouvement de trésorerie, reçu numérique, notifications."""
    if payment.account_id:
        record_movement(school=payment.school, account=payment.account, direction="in", reason="payment",
                        amount=payment.net_amount if payment.net_amount is not None else payment.amount,
                        user=actor or payment.recorded_by, session=payment.session if payment.method == "cash" else None,
                        payment=payment, note=f"Encaissement {payment.txn_ref or payment.pk}")
    issue_receipt(payment, actor or payment.recorded_by)
    inv = payment.invoice
    who = inv.learner.full_name if inv.learner else (inv.organization.name if inv.organization else "")
    notify_roles(payment.school_id, "payment_received", "Nouveau paiement reçu",
                 f"{int(payment.amount)} FCFA — {who} ({payment.get_method_display()}).", exclude=actor)
    if payment.recorded_by and payment.recorded_by != actor:
        notify(payment.recorded_by, "payment_confirmed", "Paiement confirmé", f"{int(payment.amount)} FCFA — {who}.")
    check_suspicious(payment)


def issue_receipt(payment, actor=None):
    existing = payment.receipts.filter(status="valid").first()
    if existing:
        return existing
    number = payment.receipt_number or f"REC-{payment.school_id}-{timezone.localdate():%Y%m}-{payment.pk:06d}"
    return Receipt.objects.create(
        school=payment.school, payment=payment, number=number, verification_code=secrets.token_urlsafe(18),
        issued_by=actor, amount=payment.amount, balance_after=payment.invoice.balance if payment.invoice_id else 0)


def check_suspicious(payment):
    """Détection d'anomalies simples : montant élevé, référence déjà vue."""
    st = settings_for(payment.school)
    reasons = []
    if payment.method in ELECTRONIC and st.suspicious_amount and payment.amount >= st.suspicious_amount:
        reasons.append(f"montant élevé ({int(payment.amount)} FCFA)")
    if payment.reference and Payment.objects.filter(school=payment.school, reference=payment.reference).exclude(pk=payment.pk).exists():
        reasons.append("référence déjà utilisée")
    if reasons:
        notify_roles(payment.school_id, "momo_suspect", "Transaction Mobile Money suspecte",
                     f"{payment.txn_ref} : {', '.join(reasons)}.")
    return reasons


def duplicate_reference(school, method, reference, exclude=None):
    """RG : une référence Mobile Money ne peut être enregistrée qu'une fois (hors paiements échoués/rejetés/annulés)."""
    if not reference:
        return False
    qs = Payment.objects.filter(school=school, method=method, reference=reference).exclude(status__in=["failed", "rejected", "cancelled"])
    if exclude is not None:
        qs = qs.exclude(pk=exclude.pk)
    return qs.exists()


# --------------------------------------------------------------------------- annulation d'un encaissement
@transaction.atomic
def cancel_payment(payment, user, reason):
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    if not reason or not reason.strip():
        raise ValidationError({"reason": "Le motif d'annulation est obligatoire."})
    if payment.status in ("cancelled", "failed", "rejected"):
        raise ValidationError({"detail": "Ce paiement est déjà annulé ou non abouti."})
    if payment.refunded_amount > 0 or payment.status in ("refunded", "partially_refunded"):
        raise ValidationError({"detail": "Paiement déjà remboursé (en tout ou partie) : l'annulation n'est plus possible."})
    was_counted = payment.status == "confirmed"
    payment.status, payment.cancelled_at, payment.cancelled_by, payment.cancel_reason = "cancelled", timezone.now(), user, reason[:255]
    payment.save(update_fields=["status", "cancelled_at", "cancelled_by", "cancel_reason", "updated_at"])
    if was_counted:
        # écriture inverse (jamais de suppression du mouvement d'origine)
        original = payment.movements.filter(direction="in", reason="payment").first()
        if original:
            session = None
            if original.account.kind == "cash" and registers_required(payment.school):
                session = open_session_for(user, payment.school)
                if session is None or session.register.account_id != original.account_id:
                    raise ValidationError({"detail": "Ouvrez votre caisse pour annuler un encaissement en espèces (écriture inverse)."})
            record_movement(school=payment.school, account=original.account, direction="out", reason="correction",
                            amount=original.amount, user=user, session=session, payment=payment,
                            note=f"Annulation {payment.txn_ref}: {reason}"[:255])
        payment.receipts.filter(status="valid").update(status="cancelled", cancelled_at=timezone.now(), cancel_reason=reason[:255])
        payment.invoice.recompute()
        from .services import reallocate
        reallocate(payment.invoice)
    return payment


# --------------------------------------------------------------------------- remboursements
@transaction.atomic
def request_refund(payment, user, amount, reason, method="cash", account=None):
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    amount = Decimal(amount)
    pending = payment.refunds.filter(status="requested").aggregate(s=Sum("amount"))["s"] or 0
    if payment.status not in Payment.COUNTED:
        raise ValidationError({"payment": "Seul un paiement confirmé peut être remboursé."})
    if amount <= 0 or amount > payment.refundable - pending:
        raise ValidationError({"amount": f"Montant invalide (remboursable : {int(payment.refundable - pending)} FCFA)."})
    if not reason or not reason.strip():
        raise ValidationError({"reason": "Le motif est obligatoire."})
    refund = Refund.objects.create(school=payment.school, payment=payment, amount=amount, reason=reason[:255], method=method,
                                   account=account or payment.account, requested_by=user)
    notify_roles(payment.school_id, "refund_requested", "Demande de remboursement",
                 f"{int(amount)} FCFA sur {payment.txn_ref} — {reason}", exclude=user)
    st = settings_for(payment.school)
    if st.suspicious_refund_amount and amount >= st.suspicious_refund_amount:
        notify_roles(payment.school_id, "momo_suspect", "Remboursement inhabituel", f"{refund.reference} : {int(amount)} FCFA.")
    return refund


@transaction.atomic
def approve_refund(refund, user):
    refund = Refund.objects.select_for_update().select_related("payment").get(pk=refund.pk)
    if refund.status != "requested":
        raise ValidationError({"detail": "Cette demande a déjà été traitée."})
    if refund.requested_by_id == user.pk and user.role != AKWABA_ADMIN:
        raise PermissionDenied("Un remboursement doit être validé par une autre personne que le demandeur.")
    payment = Payment.objects.select_for_update().get(pk=refund.payment_id)
    if refund.amount > payment.refundable:
        raise ValidationError({"amount": "Le montant dépasse ce qui reste remboursable."})
    account = refund.account
    if account is not None:
        session = None
        if account.kind == "cash":
            reg = getattr(account, "register", None)
            session = reg.sessions.filter(status="open").first() if reg else None
            if session is None and registers_required(refund.school):
                raise ValidationError({"detail": "Aucune session de caisse ouverte pour décaisser ce remboursement en espèces."})
        record_movement(school=refund.school, account=account, direction="out", reason="refund", amount=refund.amount,
                        user=user, session=session, payment=payment, refund=refund, note=f"Remboursement {refund.reference}")
    payment.refunded_amount += refund.amount
    payment.status = "refunded" if payment.refunded_amount >= payment.amount else "partially_refunded"
    payment.save(update_fields=["refunded_amount", "status", "updated_at"])
    refund.status, refund.validated_by, refund.refund_date = "paid", user, timezone.now()
    refund.save(update_fields=["status", "validated_by", "refund_date", "updated_at"])
    payment.invoice.recompute()
    from .services import reallocate
    reallocate(payment.invoice)
    if refund.requested_by:
        notify(refund.requested_by, "expense_validated", "Remboursement validé", f"{refund.reference} : {int(refund.amount)} FCFA.")
    return refund


def reject_refund(refund, user, comment):
    if refund.status != "requested":
        raise ValidationError({"detail": "Cette demande a déjà été traitée."})
    if not comment:
        raise ValidationError({"comment": "Le motif du rejet est obligatoire."})
    refund.status, refund.validated_by, refund.review_comment = "rejected", user, comment[:255]
    refund.save(update_fields=["status", "validated_by", "review_comment", "updated_at"])
    return refund


# --------------------------------------------------------------------------- sessions de caisse
@transaction.atomic
def open_session(user, register, opening_amount, comment=""):
    if register.school_id != user.school_id and user.role != AKWABA_ADMIN:
        raise PermissionDenied("Caisse inaccessible.")
    if not register.is_active:
        raise ValidationError({"register": "Cette caisse est désactivée."})
    if CashSession.objects.filter(register=register, status="open").exists():
        raise ValidationError({"register": "Cette caisse est déjà ouverte."})
    if CashSession.objects.filter(cashier=user, status="open").exists():
        raise ValidationError({"detail": "Vous avez déjà une caisse ouverte : clôturez-la d'abord."})
    opening_amount = Decimal(opening_amount or 0)
    if opening_amount < 0:
        raise ValidationError({"opening_amount": "Montant invalide."})
    return CashSession.objects.create(school=register.school, register=register, cashier=user, opening_amount=opening_amount,
                                      opening_comment=(comment or "")[:255])


def session_totals(session):
    mv = session.movements.all()
    def total(**f):
        return mv.filter(**f).aggregate(s=Sum("amount"))["s"] or Decimal(0)
    cash_in_payments = total(direction="in", reason="payment")
    other_in = total(direction="in") - cash_in_payments
    expenses = total(direction="out", reason="expense")
    refunds = total(direction="out", reason="refund")
    transfers = total(direction="out", reason="transfer")
    corrections = total(direction="out", reason="correction")
    out_total = total(direction="out")
    return {
        "opening": int(session.opening_amount), "cash_payments": int(cash_in_payments), "other_in": int(other_in),
        "expenses": int(expenses), "refunds": int(refunds), "transfers_out": int(transfers), "corrections_out": int(corrections),
        "total_in": int(total(direction="in")), "total_out": int(out_total),
        "expected": int(session.opening_amount + total(direction="in") - out_total),
        "payments_count": session.payments.filter(status__in=Payment.COUNTED).count(),
    }


@transaction.atomic
def close_session(session, user, counted_amount, justification="", comment=""):
    session = CashSession.objects.select_for_update().get(pk=session.pk)
    if session.status != "open":
        raise ValidationError({"detail": "Cette caisse n'est pas ouverte."})
    if session.cashier_id != user.pk and not (cash_can(user, "close_register") and cash_can(user, "view_others")):
        raise PermissionDenied("Vous ne pouvez pas clôturer la caisse d'un autre utilisateur.")
    counted = Decimal(counted_amount)
    if counted < 0:
        raise ValidationError({"counted_amount": "Montant invalide."})
    totals = session_totals(session)
    gap = counted - Decimal(totals["expected"])
    if gap != 0 and not (justification or "").strip():
        raise ValidationError({"gap_justification": f"Écart de {int(gap)} FCFA : une justification est obligatoire (RG10)."})
    session.expected_amount, session.counted_amount, session.gap = totals["expected"], counted, gap
    session.gap_justification, session.close_comment = (justification or "")[:500], (comment or "")[:255]
    session.totals, session.closed_at, session.closed_by, session.status = totals, timezone.now(), user, "closed"
    session.save()
    notify_roles(session.school_id, "cash_closed", "Clôture de caisse",
                 f"{session.register} ({session.cashier}) : théorique {totals['expected']} FCFA, compté {int(counted)} FCFA.", exclude=user)
    if gap != 0:
        notify_roles(session.school_id, "cash_gap", "Écart de caisse constaté",
                     f"{session.register} ({session.cashier}) : écart de {int(gap)} FCFA. Justification : {justification}", exclude=user)
    return session


def review_session(session, user, approve, comment=""):
    if session.status != "closed":
        raise ValidationError({"detail": "Seule une clôture en attente peut être validée ou rejetée."})
    if not approve and not (comment or "").strip():
        raise ValidationError({"comment": "Le motif du rejet est obligatoire."})
    session.status = "validated" if approve else "rejected"
    session.reviewed_by, session.reviewed_at, session.review_comment = user, timezone.now(), (comment or "")[:500]
    session.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_comment", "updated_at"])
    if not approve:
        notify(session.cashier, "cash_gap", "Clôture rejetée", f"{session.register} : {comment}")
    return session


@transaction.atomic
def reopen_session(session, user, reason):
    session = CashSession.objects.select_for_update().get(pk=session.pk)
    if session.status == "open":
        raise ValidationError({"detail": "Cette caisse est déjà ouverte."})
    if not (reason or "").strip():
        raise ValidationError({"reason": "Le motif de réouverture est obligatoire."})
    if CashSession.objects.filter(register=session.register, status="open").exists():
        raise ValidationError({"detail": "Une autre session est déjà ouverte sur cette caisse."})
    session.status, session.reopen_count = "open", session.reopen_count + 1
    session.reviewed_by, session.reviewed_at, session.review_comment = user, timezone.now(), f"Réouverture : {reason}"[:500]
    session.save(update_fields=["status", "reopen_count", "reviewed_by", "reviewed_at", "review_comment", "updated_at"])
    return session


# --------------------------------------------------------------------------- dépenses
def submit_expense(expense, user):
    if expense.status not in ("draft", "rejected"):
        raise ValidationError({"detail": "Cette dépense ne peut plus être soumise."})
    expense.status, expense.requester = "submitted", expense.requester or user
    expense.save(update_fields=["status", "requester", "updated_at"])
    limit = settings_for(expense.school).expense_auto_approve_limit
    if limit and expense.amount <= limit:
        return approve_expense(expense, user, auto=True)
    notify_roles(expense.school_id, "expense_submitted", "Dépense soumise", f"{expense.reference} — {int(expense.amount)} FCFA : {expense.label}",
                 exclude=user)
    return expense


def approve_expense(expense, user, auto=False):
    if expense.status != "submitted":
        raise ValidationError({"detail": "Seule une dépense soumise peut être approuvée."})
    if not auto and expense.requester_id == user.pk and user.role not in (AKWABA_ADMIN, DIRECTOR):
        raise PermissionDenied("Une dépense doit être approuvée par une autre personne que le demandeur.")
    expense.status, expense.validator, expense.validated_at = "approved", user, timezone.now()
    expense.save(update_fields=["status", "validator", "validated_at", "updated_at"])
    if expense.requester and expense.requester_id != user.pk:
        notify(expense.requester, "expense_validated", "Dépense approuvée", f"{expense.reference} : {int(expense.amount)} FCFA.")
    return expense


def reject_expense(expense, user, reason):
    if expense.status != "submitted":
        raise ValidationError({"detail": "Seule une dépense soumise peut être rejetée."})
    if not (reason or "").strip():
        raise ValidationError({"reason": "Le motif du rejet est obligatoire."})
    expense.status, expense.validator, expense.validated_at, expense.reject_reason = "rejected", user, timezone.now(), reason[:255]
    expense.save(update_fields=["status", "validator", "validated_at", "reject_reason", "updated_at"])
    if expense.requester:
        notify(expense.requester, "expense_validated", "Dépense rejetée", f"{expense.reference} : {reason}")
    return expense


@transaction.atomic
def pay_expense(expense, user, account=None):
    expense = Expense.objects.select_for_update().get(pk=expense.pk)
    if expense.status != "approved":
        raise ValidationError({"detail": "Seule une dépense approuvée peut être décaissée."})
    account = account or expense.account
    if account is None:
        raise ValidationError({"account": "Choisissez le compte (caisse, Mobile Money, banque) qui décaisse."})
    if account.school_id != expense.school_id:
        raise ValidationError({"account": "Compte inaccessible."})
    session = None
    if account.kind == "cash":
        session = open_session_for(user, expense.school)
        if session is None or session.register.account_id != account.pk:
            if registers_required(expense.school):
                raise ValidationError({"detail": "Ouvrez la caisse correspondante pour décaisser en espèces."})
            session = None
    record_movement(school=expense.school, account=account, direction="out", reason="expense", amount=expense.amount,
                    user=user, session=session, expense=expense, note=f"{expense.reference} {expense.label}")
    expense.status, expense.account = "paid", account
    expense.save(update_fields=["status", "account", "updated_at"])
    return expense


# --------------------------------------------------------------------------- transferts internes (RG11 : jamais une recette)
def create_transfer(user, school, source, destination, amount, reason, date=None):
    amount = Decimal(amount)
    if source.pk == destination.pk:
        raise ValidationError({"destination": "Le compte destinataire doit être différent de la source."})
    if source.school_id != school.pk or destination.school_id != school.pk:
        raise ValidationError({"source": "Compte inaccessible."})
    if amount <= 0:
        raise ValidationError({"amount": "Montant invalide."})
    return Transfer.objects.create(school=school, source=source, destination=destination, amount=amount, reason=reason[:255],
                                   date=date or timezone.localdate(), initiated_by=user)


@transaction.atomic
def validate_transfer(transfer, user):
    transfer = Transfer.objects.select_for_update().get(pk=transfer.pk)
    if transfer.status != "pending":
        raise ValidationError({"detail": "Ce transfert a déjà été traité."})
    if transfer.initiated_by_id == user.pk and user.role not in (AKWABA_ADMIN, DIRECTOR):
        raise PermissionDenied("Un transfert doit être validé par une autre personne que l'initiateur.")
    if transfer.source.balance < transfer.amount:
        raise ValidationError({"amount": f"Solde insuffisant sur {transfer.source} ({int(transfer.source.balance)} FCFA)."})

    def session_of(account):
        reg = getattr(account, "register", None) if account.kind == "cash" else None
        return reg.sessions.filter(status="open").first() if reg else None

    src_session = session_of(transfer.source)
    if transfer.source.kind == "cash" and src_session is None and registers_required(transfer.school):
        raise ValidationError({"detail": "Ouvrez la caisse source pour effectuer ce transfert d'espèces."})
    record_movement(school=transfer.school, account=transfer.source, direction="out", reason="transfer", amount=transfer.amount,
                    user=user, session=src_session, transfer=transfer, note=f"Transfert {transfer.reference} → {transfer.destination}")
    record_movement(school=transfer.school, account=transfer.destination, direction="in", reason="transfer", amount=transfer.amount,
                    user=user, session=session_of(transfer.destination), transfer=transfer,
                    note=f"Transfert {transfer.reference} ← {transfer.source}")
    transfer.status, transfer.validated_by = "validated", user
    transfer.save(update_fields=["status", "validated_by", "updated_at"])
    return transfer


def reject_transfer(transfer, user, comment):
    if transfer.status != "pending":
        raise ValidationError({"detail": "Ce transfert a déjà été traité."})
    if not (comment or "").strip():
        raise ValidationError({"comment": "Le motif du rejet est obligatoire."})
    transfer.status, transfer.validated_by, transfer.review_comment = "rejected", user, comment[:255]
    transfer.save(update_fields=["status", "validated_by", "review_comment", "updated_at"])
    return transfer


# --------------------------------------------------------------------------- impayés / relances
def unpaid_invoices(school_id=None, date_from=None, date_to=None, min_balance=0):
    """Factures à solder : (total - payé) > 0, hors devis, brouillons et annulées."""
    qs = Invoice.objects.filter(kind=Invoice.INVOICE).exclude(status__in=["draft", "cancelled", "paid"]).select_related("learner", "organization")
    if school_id:
        qs = qs.filter(school_id=school_id)
    if date_from:
        qs = qs.filter(Q(due_date__gte=date_from) | Q(due_date__isnull=True, issue_date__gte=date_from))
    if date_to:
        qs = qs.filter(Q(due_date__lte=date_to) | Q(due_date__isnull=True, issue_date__lte=date_to))
    return [i for i in qs if i.balance > min_balance]


def invoice_age_days(invoice, today=None):
    today = today or timezone.localdate()
    ref = invoice.due_date or invoice.issue_date or invoice.created_at.date()
    return (today - ref).days


def is_overdue(invoice, today=None):
    today = today or timezone.localdate()
    if invoice.status in ("paid", "cancelled", "draft") or invoice.kind != Invoice.INVOICE or invoice.balance <= 0:
        return False
    late_installment = invoice.installments.filter(due_date__lt=today).exclude(paid_amount__gte=F("amount")).exists()
    return late_installment or bool(invoice.due_date and invoice.due_date < today)


def send_reminder(invoice, user, channels=("inapp", "sms"), message=""):
    from .models import ReminderLog
    learner = invoice.learner
    if not learner or not learner.user:
        raise ValidationError({"detail": "Ce débiteur n'a pas de compte utilisateur à notifier."})
    text = message or f"Il vous reste {int(invoice.balance)} FCFA à régler sur la facture {invoice.number}."
    notify(learner.user, "payment_reminder", "Rappel de paiement", text, channels=tuple(channels))
    return ReminderLog.objects.create(school=invoice.school, invoice=invoice, channels=list(channels), message=text, sent_by=user)


REMINDER_CHANNELS = ("email", "whatsapp", "sms", "inapp", "push")


def payment_template(first_name, total, school_name, due, link):
    """Modèle WhatsApp « rappel_paiement » (à faire approuver par Meta, catégorie Utilité, français) :
    Bonjour {{1}}, sauf erreur de notre part, il vous reste {{2}} FCFA à régler à {{3}} ({{4}}). Vous pouvez payer
    en ligne par Mobile Money ou carte depuis votre espace : {{5}} ou à l'agence. Si vous avez déjà payé, merci de
    ne pas tenir compte de ce message."""
    from django.conf import settings
    return (settings.WHATSAPP_TEMPLATE_PAYMENT, [first_name or "cher apprenant", f"{int(total):,}".replace(",", " "),
                                                 school_name, due, link])


def send_grouped_reminders(user, invoices, channels=("email",), message=""):
    """Relance groupée du secrétariat : UN message personnalisé par apprenant, qui récapitule toutes ses factures
    restant dues (reste à payer, prochaine échéance) avec le lien de paiement en ligne. Le lien ne figure que dans
    les messages envoyés hors de l'application (e-mail / SMS / WhatsApp), jamais dans la notification affichée par
    l'application mobile (règles des stores). Chaque facture relancée est inscrite dans son historique de relances."""
    from django.conf import settings
    from .models import ReminderLog
    channels = [c for c in channels if c in REMINDER_CHANNELS] or ["email"]
    link = f"{settings.PUBLIC_WEB_URL.rstrip('/')}/my-subscription"
    by_learner, skipped, failed = {}, [], []
    for inv in invoices:
        if inv.learner and inv.learner.user_id:
            by_learner.setdefault(inv.learner_id, []).append(inv)
        else:
            who = inv.organization.name if inv.organization_id else (inv.learner.full_name if inv.learner else "")
            skipped.append({"who": who, "invoice": inv.number, "reason": "Aucun compte apprenant à prévenir"})
    sent = []
    with push.batch():                      # push envoyées par paquets à la fin de la boucle
        _grouped_loop(by_learner, channels, message, user, sent, skipped, failed, link)
    return {"learners": len(sent), "invoices": sum(s["invoices"] for s in sent), "sent": sent, "skipped": skipped,
            "failed": failed}


def _grouped_loop(by_learner, channels, message, user, sent, skipped, failed, link):
    from .models import ReminderLog
    for invs in by_learner.values():
        learner = invs[0].learner
        u = learner.user
        usable = [c for c in channels if c == "inapp" or (c == "email" and u.email) or (c in ("sms", "whatsapp") and u.phone)
                  or (c == "push" and push.has_device(u))]
        if not usable:
            missing = "adresse e-mail" if channels == ["email"] else "coordonnées pour les canaux choisis"
            skipped.append({"who": learner.full_name, "invoice": ", ".join(i.number for i in invs), "reason": f"Pas d'{missing}"})
            continue
        total = sum(int(i.balance) for i in invs)
        lines, first_due = [], None
        for i in invs:
            line = f"- Facture {i.number}{f' ({i.title})' if i.title else ''} : reste {int(i.balance)} FCFA"
            nxt = next((t for t in i.installments.order_by("number") if t.paid_amount < t.amount), None)
            if nxt:
                line += f", prochaine échéance le {nxt.due_date:%d/%m/%Y} ({int(nxt.amount - nxt.paid_amount)} FCFA)"
                if first_due is None or nxt.due_date < first_due.due_date:
                    first_due = nxt
            lines.append(line)
        school = invs[0].school
        name = school.commercial_name or school.legal_name
        extra = f"\n\n{message.strip()}" if (message or "").strip() else ""
        outside = (f"Bonjour {u.first_name or learner.first_name},\n\n"
                   f"Sauf erreur de notre part, il vous reste {total} FCFA à régler :\n" + "\n".join(lines) + extra +
                   f"\n\nPayez en ligne (Mobile Money ou carte) depuis votre espace : {link}\n"
                   "Vous pouvez aussi régler à l'agence.\n\n"
                   "Si vous avez déjà payé, merci de ne pas tenir compte de ce message.\n\n"
                   f"Le secrétariat — {name}")
        inside = f"Il vous reste {total} FCFA à régler ({len(invs)} facture{'s' if len(invs) > 1 else ''})."
        due = (f"prochaine échéance le {first_due.due_date:%d/%m/%Y} : {int(first_due.amount - first_due.paid_amount)} FCFA"
               if first_due else f"{len(invs)} facture{'s' if len(invs) > 1 else ''} à solder")
        notes = notify(u, "payment_reminder", "Rappel de paiement", inside, channels=tuple(usable),
                       external_message=outside, use_settings=False,
                       whatsapp_template=payment_template(u.first_name or learner.first_name, total, name, due, link))
        for i in invs:
            ReminderLog.objects.create(school=i.school, invoice=i, channels=usable, message=outside, sent_by=user)
        for n in notes:
            if n.status != "sent":
                failed.append({"who": learner.full_name, "channel": n.channel,
                               "reason": "Aucun fournisseur configuré (message seulement journalisé)" if n.status == "logged"
                               else "Aucun téléphone enregistré" if n.channel == "push"
                               else "Refusé par le fournisseur ou numéro manquant"})
        sent.append({"who": learner.full_name, "invoices": len(invs), "channels": usable})


@transaction.atomic
def apply_discount(invoice, user, amount, reason):
    """Remise accordée sur une facture : réduit le total (jamais en dessous de ce qui est déjà payé) et l'échéancier."""
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    amount = Decimal(amount)
    if invoice.kind != Invoice.INVOICE or invoice.status in ("cancelled", "draft", "paid"):
        raise ValidationError({"detail": "Cette facture n'accepte pas de remise."})
    if not (reason or "").strip():
        raise ValidationError({"reason": "Le motif de la remise est obligatoire."})
    if amount <= 0 or amount > invoice.balance:
        raise ValidationError({"amount": f"Remise invalide (maximum : {int(invoice.balance)} FCFA, le reste à payer)."})
    invoice.total -= amount
    invoice.discount_amount += amount
    invoice.discount_reason, invoice.discount_by = reason[:255], user
    invoice.save(update_fields=["total", "discount_amount", "discount_reason", "discount_by", "updated_at"])
    left = amount
    for inst in invoice.installments.order_by("-number"):   # on réduit les dernières échéances non réglées
        cut = min(left, inst.amount - inst.paid_amount)
        if cut > 0:
            inst.amount -= cut
            inst.save(update_fields=["amount", "updated_at"])
            left -= cut
        if left <= 0:
            break
    invoice.recompute()
    return invoice
