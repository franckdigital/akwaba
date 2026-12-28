"""Remplace « QCM » par « test » dans les textes déjà enregistrés en base.

    python manage.py rename_qcm_labels            # aperçu, ne modifie rien
    python manage.py rename_qcm_labels --apply    # enregistre les changements

Textes visés : titres et descriptions des questionnaires, noms, descriptions et avantages des formules,
avantages des configurations d'offres, descriptions des supports de cours. L'historique des notifications
déjà envoyées n'est pas modifié. La commande peut être relancée : elle ne trouve plus rien la seconde fois.
"""
import re

from django.core.management.base import BaseCommand
from django.db import transaction

SINGULAR = ("un", "le", "du", "aucun", "chaque", "ce", "de")
PHRASES = [("QCM d'entraînement", "tests d'entraînement")]


def rename(text):
    if not isinstance(text, str) or "QCM" not in text:
        return text

    def word(m):
        before = text[:m.start()].rstrip()
        prev = before.split()[-1].lower() if before.split() else ""
        w = "test" if prev in SINGULAR else "tests"
        return w.capitalize() if (not before or before[-1] in "«(\"'—-:.") else w

    for a, b in PHRASES:   # pluriel par défaut, sauf après un article singulier
        text = re.sub(rf"(?<![\w']){re.escape(a)}", lambda m: b if m.start() else b.capitalize(), text)
    text = re.sub(r"\b(un|le|Le|Un) tests d'entraînement", r"\1 test d'entraînement", text)
    text = re.sub(r"^[Tt]ests d'entraînement — ", "Test d'entraînement — ", text)   # titre d'un questionnaire
    return re.sub(r"\bQCM\b", word, text)


def targets():
    from apps.admissions.models import OfferTypeConfig
    from apps.pedagogy.models import CourseMaterial, Quiz
    from apps.schools.models import Plan
    return [(Quiz, ["title", "description"]), (Plan, ["name", "description", "features"]),
            (OfferTypeConfig, ["features"]), (CourseMaterial, ["description"])]


class Command(BaseCommand):
    help = "Remplace « QCM » par « test » dans les textes enregistrés (questionnaires, formules, offres, supports)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Enregistrer les changements (sinon : aperçu)")

    @transaction.atomic
    def handle(self, *args, **opts):
        total = 0
        for model, fields in targets():
            for obj in model.objects.all().only("pk", *fields):
                changed = []
                for f in fields:
                    old = getattr(obj, f)
                    new = [rename(x) for x in old] if isinstance(old, list) else rename(old)
                    if new != old:
                        setattr(obj, f, new)
                        changed.append(f)
                        self.stdout.write(f"{model.__name__} #{obj.pk} {f} : {old!r}\n    -> {new!r}")
                if changed:
                    total += 1
                    if opts["apply"]:
                        obj.save(update_fields=changed)
        verb = "modifié(s)" if opts["apply"] else "à modifier (relancez avec --apply pour enregistrer)"
        self.stdout.write(self.style.SUCCESS(f"{total} enregistrement(s) {verb}."))
