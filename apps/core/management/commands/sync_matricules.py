"""Aligne le numéro de dossier (matricule) des apprenants existants sur leur numéro de pièce d'identité."""
from django.core.management.base import BaseCommand

from apps.learners.models import Learner


class Command(BaseCommand):
    help = "Remplace le matricule généré par le numéro de pièce d'identité quand il est connu (et libre dans l'auto-école)."

    def handle(self, *args, **opts):
        changed = 0
        for learner in Learner.objects.exclude(id_document_hash=""):
            before = learner.matricule
            learner.sync_matricule()
            if learner.matricule != before:
                learner.save(update_fields=["matricule", "updated_at"])
                changed += 1
        self.stdout.write(self.style.SUCCESS(f"{changed} dossier(s) mis à jour."))
