"""Supprime tous les cours SAUF ceux dont les titres sont donnés (--keep). Simulation par défaut ; --apply pour supprimer.
La suppression est définitive : elle efface aussi les contenus, inscriptions et progressions liés aux cours supprimés.

Exemple (production) :
  python manage.py prune_courses --keep "Quelques définitions" "Signalisation" "La conduite" "Le conducteur" "Le véhicule" "Les permis"
  python manage.py prune_courses --keep ... --apply
"""
import unicodedata

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.pedagogy.models import Course


def norm(text):
    return "".join(c for c in unicodedata.normalize("NFD", text.strip().lower()) if unicodedata.category(c) != "Mn")


class Command(BaseCommand):
    help = "Supprime tous les cours sauf ceux listés dans --keep (simulation par défaut)."

    def add_arguments(self, parser):
        parser.add_argument("--keep", nargs="+", required=True, help="Titres des cours à conserver (accents et casse ignorés)")
        parser.add_argument("--apply", action="store_true", help="Supprime réellement (sinon : simulation)")

    def handle(self, *args, **opts):
        keep = {norm(t) for t in opts["keep"]}
        courses = list(Course.objects.all())
        titles = {norm(c.title) for c in courses}
        missing = [t for t in opts["keep"] if norm(t) not in titles]
        if missing:   # garde-fou : une faute de frappe ne doit jamais conduire à supprimer un cours qu'on voulait garder
            raise CommandError(f"Titre(s) à conserver introuvable(s) : {missing}. Rien n'a été supprimé.")
        kept = [c for c in courses if norm(c.title) in keep]
        doomed = [c for c in courses if norm(c.title) not in keep]
        self.stdout.write(self.style.SUCCESS(f"À CONSERVER ({len(kept)}) :"))
        for c in kept:
            self.stdout.write(f"  = {c.id} {c.title}")
        self.stdout.write(self.style.WARNING(f"À SUPPRIMER ({len(doomed)}) :"))
        for c in doomed:
            self.stdout.write(f"  - {c.id} {c.title}  [{c.materials.count()} contenu(s), {c.enrollments.count()} inscription(s)]")
        if not opts["apply"]:
            self.stdout.write("Simulation : rien n'a été supprimé. Ajoutez --apply pour supprimer.")
            return
        with transaction.atomic():
            for c in doomed:
                c.delete()
        self.stdout.write(self.style.SUCCESS(f"{len(doomed)} cours supprimé(s)."))
