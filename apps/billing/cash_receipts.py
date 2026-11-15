"""Reçus numériques : PDF A5 (logo, QR de vérification), duplicata, ticket thermique 58/80 mm, envoi."""
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.core.mail import EmailMessage
from django.utils import timezone
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.pagesizes import A5
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from apps.core.messaging import send_text

LOGO = Path(settings.BASE_DIR).parent / "web" / "public" / "logo.png"


def verify_url(receipt):
    return f"{settings.PUBLIC_WEB_URL}/verifier-recu/{receipt.verification_code}"


def _fmt(n):
    return f"{int(n):,}".replace(",", " ") + " FCFA"


def _qr(c, text, x, y, size):
    w = QrCodeWidget(text)
    b = w.getBounds()
    d = Drawing(size, size, transform=[size / (b[2] - b[0]), 0, 0, size / (b[3] - b[1]), 0, 0])
    d.add(w)
    renderPDF.draw(d, c, x, y)


def _lines(receipt):
    p = receipt.payment
    inv = p.invoice
    learner = inv.learner
    who = learner.full_name if learner else (inv.organization.name if inv.organization else (p.payer_name or ""))
    cashier = p.recorded_by
    paid_at = timezone.localtime(p.paid_at) if p.paid_at else timezone.localtime(receipt.created_at)
    return [
        ("Reçu n°", receipt.number), ("Date", f"{paid_at:%d/%m/%Y %H:%M}"), ("Candidat", who),
        ("Matricule", learner.matricule if learner else "—"),
        ("Prestation", (p.category.label if p.category else inv.title) or "Règlement de facture"),
        ("Facture", inv.number), ("Montant payé", _fmt(receipt.amount)), ("Reste dû", _fmt(receipt.balance_after)),
        ("Mode de paiement", p.get_method_display()), ("Référence", p.txn_ref + (f" / {p.reference}" if p.reference else "")),
        ("Caissier", (f"{cashier.first_name} {cashier.last_name}".strip() or cashier.email) if cashier else "—"),
    ]


def receipt_pdf(receipt, duplicata=False):
    school = receipt.school
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A5)
    w, h = A5
    if LOGO.exists():
        try:
            c.drawImage(ImageReader(str(LOGO)), 28, h - 78, width=60, height=50, preserveAspectRatio=True, mask="auto")
        except Exception:  # pragma: no cover
            pass
    c.setFont("Helvetica-Bold", 13)
    c.drawString(100, h - 44, getattr(school, "commercial_name", "") or str(school))
    c.setFont("Helvetica", 8.5)
    c.drawString(100, h - 58, " · ".join(x for x in (school.address, school.phone, school.email) if x)[:80])
    c.setStrokeColorRGB(0.88, 0.13, 0.15)
    c.setLineWidth(1.5)
    c.line(28, h - 88, w - 28, h - 88)
    c.setFont("Helvetica-Bold", 16)
    c.drawString(28, h - 112, "REÇU DE PAIEMENT")
    y = h - 138
    for label, value in _lines(receipt):
        c.setFont("Helvetica", 9.5)
        c.setFillGray(0.4)
        c.drawString(28, y, label)
        c.setFillGray(0)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(130, y, str(value)[:48])
        y -= 17
    _qr(c, verify_url(receipt), w - 118, 40, 90)
    c.setFont("Helvetica", 7)
    c.drawString(w - 118, 30, "Scannez pour vérifier ce reçu")
    c.setFont("Helvetica", 7.5)
    c.drawString(28, 40, "Document électronique non modifiable — toute correction passe par une annulation.")
    if receipt.status == "cancelled":
        stamp, rgb = "ANNULÉ", (0.8, 0.1, 0.1)
    elif duplicata:
        stamp, rgb = "DUPLICATA", (0.3, 0.3, 0.3)
    else:
        stamp = None
    if stamp:
        c.saveState()
        c.setFillColorRGB(*rgb, alpha=0.28) if hasattr(c, "setFillAlpha") else c.setFillColorRGB(*rgb)
        c.setFont("Helvetica-Bold", 54)
        c.translate(w / 2, h / 2 - 20)
        c.rotate(30)
        c.drawCentredString(0, 0, stamp)
        c.restoreState()
    c.showPage()
    c.save()
    return buf.getvalue()


def receipt_thermal_pdf(receipt, width_mm=80, duplicata=False):
    """Ticket pour imprimante thermique 58 ou 80 mm (hauteur adaptée au contenu)."""
    width = (58 if int(width_mm) == 58 else 80) * 72 / 25.4
    lines = _lines(receipt)
    height = 150 + 14 * len(lines) + 90
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(width, height))
    y = height - 20
    c.setFont("Helvetica-Bold", 9)
    c.drawCentredString(width / 2, y, (getattr(receipt.school, "commercial_name", "") or str(receipt.school))[:30])
    y -= 12
    c.setFont("Helvetica", 7)
    c.drawCentredString(width / 2, y, (receipt.school.phone or "")[:30])
    y -= 14
    c.setFont("Helvetica-Bold", 8)
    c.drawCentredString(width / 2, y, "REÇU DE PAIEMENT" + (" — DUPLICATA" if duplicata else "") + (" — ANNULÉ" if receipt.status == "cancelled" else ""))
    y -= 14
    for label, value in lines:
        c.setFont("Helvetica", 6.5)
        c.drawString(6, y, f"{label}:")
        c.setFont("Helvetica-Bold", 7)
        c.drawRightString(width - 6, y, str(value)[:26])
        y -= 12
    _qr(c, verify_url(receipt), (width - 70) / 2, 14, 70)
    c.showPage()
    c.save()
    return buf.getvalue()


def send_receipt(receipt, channel, to=None):
    p = receipt.payment
    learner = p.invoice.learner
    text = (f"Reçu {receipt.number} — {_fmt(receipt.amount)} reçus le {timezone.localtime(receipt.created_at):%d/%m/%Y}. "
            f"Vérification : {verify_url(receipt)}")
    if channel == "email":
        email = to or (learner.email if learner else "")
        if not email:
            return False
        msg = EmailMessage(f"Votre reçu {receipt.number}", text, None, [email])
        msg.attach(f"{receipt.number}.pdf", receipt_pdf(receipt), "application/pdf")
        msg.send(fail_silently=True)
        return True
    if channel == "whatsapp":
        phone = to or (learner.phone if learner else "") or p.payer_phone
        if not phone:
            return False
        send_text("whatsapp", phone, text)
        return True
    return False
