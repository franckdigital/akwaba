"""Tableau de bord, rapports financiers et exports (CSV / XLSX / PDF) du module de caisse."""
import csv
import io
from collections import OrderedDict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import CharField, Count, F, Q, Sum, Value
from django.db.models.functions import Coalesce, Concat, TruncDate, TruncMonth
from django.http import HttpResponse
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.permissions import AKWABA_ADMIN

from .cash_services import ELECTRONIC, invoice_age_days, is_overdue, unpaid_invoices
from .models import (CashMovement, CashSession, Expense, FinancialAccount, Invoice, Payment, Refund, Transfer)


# --------------------------------------------------------------------------- filtres
def _date(value):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise ValidationError({"date": f"Date invalide : {value}"})


def school_id_for(user, params):
    if user.role == AKWABA_ADMIN:
        return int(params["school"]) if params.get("school") else None
    return user.school_id


def parse_filters(user, params):
    return {
        "school_id": school_id_for(user, params), "date_from": _date(params.get("from") or params.get("date_from")),
        "date_to": _date(params.get("to") or params.get("date_to")), "cashier": params.get("cashier") or None,
        "method": params.get("method") or None, "category": params.get("category") or None,
        "learner": params.get("learner") or None, "status": params.get("status") or None,
    }


def payments_qs(f, counted=True):
    qs = Payment.objects.select_related("invoice__learner", "recorded_by", "category", "session__register")
    if f["school_id"]:
        qs = qs.filter(school_id=f["school_id"])
    if f["status"]:
        qs = qs.filter(status=f["status"])
    elif counted:
        qs = qs.filter(status__in=Payment.COUNTED)
    if f["cashier"]:
        qs = qs.filter(recorded_by_id=f["cashier"])
    if f["method"]:
        qs = qs.filter(method=f["method"])
    if f["category"]:
        qs = qs.filter(category_id=f["category"])
    if f["learner"]:
        qs = qs.filter(invoice__learner_id=f["learner"])
    return qs


def in_period(qs, f, field="paid_at"):
    if f["date_from"]:
        qs = qs.filter(**{f"{field}__date__gte": f["date_from"]})
    if f["date_to"]:
        qs = qs.filter(**{f"{field}__date__lte": f["date_to"]})
    return qs


def _sum(qs, field="amount"):
    return int(qs.aggregate(s=Sum(field))["s"] or 0)


def expenses_qs(f):
    qs = Expense.objects.filter(status="paid")
    if f["school_id"]:
        qs = qs.filter(school_id=f["school_id"])
    return qs


def last_12_months(today=None):
    today = today or timezone.localdate()
    y, m = today.year, today.month
    out = []
    for i in range(11, -1, -1):
        mm = m - i
        yy = y
        while mm <= 0:
            mm += 12
            yy -= 1
        out.append((yy, mm))
    return out


def _label(ym):
    return f"{ym[0]}-{ym[1]:02d}"


def _month_series(qs, field, amount="amount", months=None):
    months = months or last_12_months()
    start = date(months[0][0], months[0][1], 1)
    rows = (qs.filter(**{f"{field}__gte": start}).annotate(m=TruncMonth(field)).values("m").annotate(t=Sum(amount)))
    by = {(r["m"].year, r["m"].month): int(r["t"] or 0) for r in rows if r["m"]}
    return [{"month": _label(ym), "total": by.get(ym, 0)} for ym in months]


# --------------------------------------------------------------------------- tableau de bord
def dashboard(user, params):
    f = parse_filters(user, params)
    today = timezone.localdate()
    base = payments_qs(f)
    paid_date = base.filter(paid_at__isnull=False)
    day = paid_date.filter(paid_at__date=today)
    month = paid_date.filter(paid_at__year=today.year, paid_at__month=today.month)
    year = paid_date.filter(paid_at__year=today.year)
    period = in_period(paid_date, f) if (f["date_from"] or f["date_to"]) else month
    sid = f["school_id"]
    accounts = FinancialAccount.objects.filter(is_active=True)
    refunds = Refund.objects.filter(status="paid")
    inv_unpaid = unpaid_invoices(sid)
    if sid:
        accounts = accounts.filter(school_id=sid)
        refunds = refunds.filter(school_id=sid)
    refunds_period = in_period(refunds, f, "refund_date") if (f["date_from"] or f["date_to"]) else refunds.filter(
        refund_date__year=today.year, refund_date__month=today.month)
    exp = expenses_qs(f)
    cash_accounts = [a for a in accounts if a.kind == "cash"]
    kpis = {
        "revenue_today": _sum(day), "revenue_month": _sum(month), "revenue_year": _sum(year),
        "cash_collected": _sum(period.filter(method="cash")),
        "mobile_collected": _sum(period.filter(method__in=ELECTRONIC)),
        "expenses_today": _sum(exp.filter(date=today)),
        "cash_balance": int(sum(a.balance for a in cash_accounts)),
        "unpaid_total": int(sum(i.balance for i in inv_unpaid)),
        "payments_count": period.count(),
        "refunds_total": _sum(refunds_period),
        "period_revenue": _sum(period),
    }
    months = last_12_months()
    by_cat = (period.values("category__label").annotate(t=Sum("amount")).order_by("-t"))
    by_cashier = (period.values("recorded_by_id", "recorded_by__first_name", "recorded_by__last_name").annotate(t=Sum("amount"), n=Count("id")).order_by("-t"))
    charts = {
        "revenue_12m": _month_series(paid_date, "paid_at", months=months),
        "expenses_12m": _month_series(exp, "date", months=months),
        "methods": {"cash": kpis["cash_collected"], "mobile_money": kpis["mobile_collected"],
                    "other": _sum(period.exclude(method__in=ELECTRONIC | {"cash"}))},
        "by_category": [{"label": r["category__label"] or "Sans catégorie", "total": int(r["t"] or 0)} for r in by_cat],
        "by_cashier": [{"cashier": (f"{r['recorded_by__first_name'] or ''} {r['recorded_by__last_name'] or ''}".strip() or "Système"),
                        "total": int(r["t"] or 0), "count": r["n"]} for r in by_cashier],
        "unpaid_12m": _unpaid_series(sid, months),
    }
    open_sessions = CashSession.objects.filter(status="open")
    pending_ops = {
        "sessions_to_review": CashSession.objects.filter(status="closed", **({"school_id": sid} if sid else {})).count(),
        "expenses_submitted": Expense.objects.filter(status="submitted", **({"school_id": sid} if sid else {})).count(),
        "refunds_requested": Refund.objects.filter(status="requested", **({"school_id": sid} if sid else {})).count(),
        "transfers_pending": Transfer.objects.filter(status="pending", **({"school_id": sid} if sid else {})).count(),
        "external_to_verify": Payment.objects.filter(is_external=True, status="pending", **({"school_id": sid} if sid else {})).count(),
        "open_sessions": (open_sessions.filter(school_id=sid) if sid else open_sessions).count(),
    }
    return {"kpis": kpis, "charts": charts, "pending": pending_ops,
            "accounts": [{"id": a.pk, "label": a.label, "kind": a.kind, "operator": a.operator, "balance": int(a.balance)} for a in accounts]}


def _unpaid_series(sid, months):
    """Encours fin de mois = factures émises jusqu'à la fin du mois - paiements comptabilisés jusqu'à la fin du mois."""
    invs = Invoice.objects.filter(kind=Invoice.INVOICE).exclude(status__in=["draft", "cancelled"])
    pays = Payment.objects.filter(status__in=Payment.COUNTED, paid_at__isnull=False)
    if sid:
        invs, pays = invs.filter(school_id=sid), pays.filter(school_id=sid)
    out = []
    for y, m in months:
        end = date(y + (m == 12), (m % 12) + 1, 1) - timedelta(days=1)
        billed = _sum(invs.filter(Q(issue_date__lte=end) | Q(issue_date__isnull=True, created_at__date__lte=end)), "total")
        paid = _sum(pays.filter(paid_at__date__lte=end))
        out.append({"month": _label((y, m)), "total": max(billed - paid, 0)})
    return out


# --------------------------------------------------------------------------- rapports tabulaires
class Report:
    def __init__(self, title, headers, rows, totals=None):
        self.title, self.headers, self.rows, self.totals = title, headers, rows, totals


def _name(u):
    return (f"{u.first_name} {u.last_name}".strip() or u.email) if u else "Système"


def revenue_report(user, params):
    f = parse_filters(user, params)
    by = params.get("by", "journal")
    qs = in_period(payments_qs(f), f)
    if by == "journal":
        rows = [[p.txn_ref, p.paid_at and timezone.localtime(p.paid_at).strftime("%d/%m/%Y %H:%M"),
                 p.invoice.learner.full_name if p.invoice.learner else (p.invoice.organization.name if p.invoice.organization else ""),
                 p.invoice.learner.matricule if p.invoice.learner else "", p.category.label if p.category else "",
                 p.get_method_display(), int(p.amount), int(p.fee), int(p.net_amount if p.net_amount is not None else p.amount),
                 p.receipt_number, _name(p.recorded_by), p.get_status_display()] for p in qs.order_by("-paid_at")]
        return Report("Journal des encaissements",
                      ["Référence", "Date", "Candidat", "Matricule", "Prestation", "Mode", "Montant", "Frais", "Net", "Reçu", "Caissier", "Statut"],
                      rows, {"Montant": sum(r[6] for r in rows)})
    groupers = {
        "day": (lambda q: q.annotate(k=TruncDate("paid_at")).values("k"), lambda k: k and k.strftime("%d/%m/%Y"), "Jour"),
        "month": (lambda q: q.annotate(k=TruncMonth("paid_at")).values("k"), lambda k: k and k.strftime("%m/%Y"), "Mois"),
        "cashier": (lambda q: q.values(k=Coalesce("recorded_by__last_name", "recorded_by__email", output_field=CharField())), lambda k: k or "Système", "Caissier"),
        "candidate": (lambda q: q.values(k=Concat("invoice__learner__last_name", Value(" "), "invoice__learner__first_name", output_field=CharField())), lambda k: (k or "").strip() or "Organisation / tiers", "Candidat"),
        "service": (lambda q: q.values(k=F("category__label")), lambda k: k or "Sans catégorie", "Prestation"),
        "method": (lambda q: q.values(k=F("method")), lambda k: dict(Payment._meta.get_field("method").choices).get(k, k), "Mode de paiement"),
        "operator": (lambda q: q.filter(method__in=ELECTRONIC).values(k=F("method")), lambda k: dict(Payment._meta.get_field("method").choices).get(k, k), "Opérateur Mobile Money"),
    }
    if by not in groupers:
        raise ValidationError({"by": f"Regroupement inconnu : {by}"})
    group, label, head = groupers[by]
    agg = group(qs).annotate(n=Count("id"), total=Sum("amount"), fees=Sum("fee")).order_by("k" if by in ("day", "month") else "-total")
    rows = [[label(r["k"]), r["n"], int(r["total"] or 0), int(r["fees"] or 0), int((r["total"] or 0) - (r["fees"] or 0))] for r in agg]
    return Report(f"Encaissements par {head.lower()}", [head, "Nombre", "Montant", "Frais", "Net"], rows,
                  {"Nombre": sum(r[1] for r in rows), "Montant": sum(r[2] for r in rows)})


def expenses_report(user, params):
    f = parse_filters(user, params)
    by = params.get("by", "journal")
    qs = expenses_qs(f)
    if f["date_from"]:
        qs = qs.filter(date__gte=f["date_from"])
    if f["date_to"]:
        qs = qs.filter(date__lte=f["date_to"])
    if params.get("method"):
        qs = qs.filter(method=params["method"])
    if by == "journal":
        rows = [[e.reference, e.date.strftime("%d/%m/%Y"), e.label or e.description, e.expense_category.label if e.expense_category else e.get_category_display(),
                 e.payee, e.get_method_display() if e.method else "", int(e.amount), _name(e.requester), _name(e.validator)]
                for e in qs.select_related("expense_category", "requester", "validator").order_by("-date")]
        return Report("Journal des dépenses", ["Référence", "Date", "Libellé", "Catégorie", "Bénéficiaire", "Mode", "Montant", "Demandeur", "Validateur"],
                      rows, {"Montant": sum(r[6] for r in rows)})
    keys = {"category": "expense_category__label", "period": "date", "user": "requester__last_name", "method": "method"}
    if by not in keys:
        raise ValidationError({"by": f"Regroupement inconnu : {by}"})
    agg = qs.values(keys[by]).annotate(n=Count("id"), total=Sum("amount")).order_by("-total")
    rows = [[str(r[keys[by]] or "—"), r["n"], int(r["total"] or 0)] for r in agg]
    return Report(f"Dépenses par {by}", [by.capitalize(), "Nombre", "Montant"], rows, {"Montant": sum(r[2] for r in rows)})


def cash_flow_report(user, params):
    f = parse_filters(user, params)
    kind = params.get("kind", "accounts")
    sid = f["school_id"]
    sc = {"school_id": sid} if sid else {}
    if kind == "accounts":
        accts = FinancialAccount.objects.filter(**sc)
        rows = [[a.label, a.get_kind_display(), a.operator, a.identifier, a.holder, int(a.opening_balance), int(a.balance), "Oui" if a.is_active else "Non"] for a in accts]
        return Report("Situation des comptes et caisses", ["Compte", "Type", "Opérateur", "Identifiant", "Titulaire", "Solde d'ouverture", "Solde théorique", "Actif"],
                      rows, {"Solde théorique": sum(r[6] for r in rows)})
    if kind == "movements":
        qs = CashMovement.objects.filter(**sc).select_related("account", "created_by")
        qs = in_period(qs, f, "created_at")
        if params.get("account"):
            qs = qs.filter(account_id=params["account"])
        rows = [[m.reference, timezone.localtime(m.created_at).strftime("%d/%m/%Y %H:%M"), m.account.label, m.get_direction_display(),
                 m.get_reason_display(), int(m.amount), m.note, _name(m.created_by)] for m in qs]
        return Report("Journal des mouvements", ["Référence", "Date", "Compte", "Sens", "Motif", "Montant", "Note", "Utilisateur"], rows,
                      {"Entrées": sum(r[5] for r in rows if r[3] == "Entrée"), "Sorties": sum(r[5] for r in rows if r[3] == "Sortie")})
    if kind == "transfers":
        qs = in_period(Transfer.objects.filter(**sc).select_related("source", "destination"), f, "created_at")
        rows = [[t.reference, t.date.strftime("%d/%m/%Y"), t.source.label, t.destination.label, int(t.amount), t.reason, t.get_status_display()] for t in qs]
        return Report("État des transferts", ["Référence", "Date", "Source", "Destination", "Montant", "Motif", "Statut"], rows, {"Montant": sum(r[4] for r in rows)})
    if kind == "refunds":
        qs = in_period(Refund.objects.filter(**sc).select_related("payment"), f, "created_at")
        rows = [[r.reference, r.payment.txn_ref, int(r.payment.amount), int(r.amount), r.reason, r.get_status_display(), _name(r.requested_by), _name(r.validated_by)] for r in qs]
        return Report("État des remboursements", ["Référence", "Paiement", "Montant initial", "Remboursé", "Motif", "Statut", "Demandeur", "Validateur"], rows,
                      {"Remboursé": sum(r[3] for r in rows if r[5] == "Remboursé")})
    if kind in ("sessions", "gaps"):
        qs = in_period(CashSession.objects.filter(**sc).select_related("register", "cashier"), f, "opened_at")
        if kind == "gaps":
            qs = qs.exclude(gap__isnull=True).exclude(gap=0)
        rows = [[s.register.name, _name(s.cashier), timezone.localtime(s.opened_at).strftime("%d/%m/%Y %H:%M"),
                 s.closed_at and timezone.localtime(s.closed_at).strftime("%d/%m/%Y %H:%M"), int(s.opening_amount),
                 s.expected_amount is not None and int(s.expected_amount), s.counted_amount is not None and int(s.counted_amount),
                 s.gap is not None and int(s.gap), s.gap_justification, s.get_status_display()] for s in qs]
        return Report("État des écarts de caisse" if kind == "gaps" else "État des clôtures",
                      ["Caisse", "Caissier", "Ouverture", "Clôture", "Fonds initial", "Théorique", "Compté", "Écart", "Justification", "Statut"], rows)
    raise ValidationError({"kind": f"Rapport inconnu : {kind}"})


def unpaid_report(user, params):
    f = parse_filters(user, params)
    rows = []
    for i in unpaid_invoices(f["school_id"], f["date_from"], f["date_to"]):
        age = invoice_age_days(i)
        who = i.learner.full_name if i.learner else (i.organization.name if i.organization else "")
        rows.append([who, i.learner.matricule if i.learner else "", i.learner.phone if i.learner else "", i.number, int(i.total), int(i.paid), int(i.balance),
                     i.due_date and i.due_date.strftime("%d/%m/%Y"), max(age, 0), "Oui" if is_overdue(i) else "Non",
                     "Partiellement payée" if i.paid > 0 else "Totalement impayée"])
    kind = params.get("kind")
    if kind == "partial":
        rows = [r for r in rows if r[10] == "Partiellement payée"]
    elif kind == "unpaid":
        rows = [r for r in rows if r[10] == "Totalement impayée"]
    rows.sort(key=lambda r: -r[6])
    return Report("Candidats débiteurs", ["Candidat", "Matricule", "Téléphone", "Facture", "Total", "Payé", "Reste dû", "Échéance", "Ancienneté (j)", "En retard", "Situation"],
                  rows, {"Reste dû": sum(r[6] for r in rows)})


# --------------------------------------------------------------------------- exports
def export_response(report, fmt, filename):
    fmt = (fmt or "json").lower()
    if fmt == "json":
        return None
    rows = [["" if c is None or c is False else c for c in r] for r in report.rows]
    if report.totals:
        rows.append([])
        rows.append(["TOTAUX"] + [f"{k}: {v}" for k, v in report.totals.items()])
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(report.headers)
        w.writerows(rows)
        resp = HttpResponse("﻿" + buf.getvalue(), content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="{filename}.csv"'
        return resp
    if fmt == "xlsx":
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        wb = Workbook()
        ws = wb.active
        ws.title = report.title[:31]
        ws.append(report.headers)
        for c in ws[1]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="E02027")
        for r in rows:
            ws.append(r)
        for col in ws.columns:
            ws.column_dimensions[col[0].column_letter].width = min(max(len(str(c.value or "")) for c in col) + 2, 45)
        out = io.BytesIO()
        wb.save(out)
        resp = HttpResponse(out.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="{filename}.xlsx"'
        return resp
    if fmt == "pdf":
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
        out = io.BytesIO()
        doc = SimpleDocTemplate(out, pagesize=landscape(A4), leftMargin=24, rightMargin=24, topMargin=24, bottomMargin=24)
        styles = getSampleStyleSheet()
        cell = styles["BodyText"]
        cell.fontSize = 7
        data = [[Paragraph(str(h), cell) for h in report.headers]] + [[Paragraph(str(c), cell) for c in r] for r in rows]
        t = Table(data, repeatRows=1)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E02027")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                               ("GRID", (0, 0), (-1, -1), 0.25, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        doc.build([Paragraph(report.title, styles["Title"]), Paragraph(f"Édité le {timezone.localtime():%d/%m/%Y %H:%M}", styles["Normal"]), Spacer(1, 8), t])
        resp = HttpResponse(out.getvalue(), content_type="application/pdf")
        resp["Content-Disposition"] = f'attachment; filename="{filename}.pdf"'
        return resp
    raise ValidationError({"format": "Format inconnu (json, csv, xlsx, pdf)."})


def report_payload(report):
    return {"title": report.title, "headers": report.headers, "rows": [["" if c is None or c is False else c for c in r] for r in report.rows],
            "totals": report.totals or {}}
