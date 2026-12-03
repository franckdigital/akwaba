from django.db import migrations


def accept_subscribed_quotes(apps, schema_editor):
    """Rattrapage : les demandes « Recevable » / « Devis envoyé » d'apprenants qui ont déjà souscrit au plan de cette
    offre restaient « en cours » et bloquaient toute nouvelle demande de devis. Elles passent à « Acceptée », comme le
    fait désormais l'activation d'un abonnement (subscriptions.services.accept_quote_for_order)."""
    IndividualQuote = apps.get_model("admissions", "IndividualQuote")
    LearnerSubscription = apps.get_model("subscriptions", "LearnerSubscription")
    for q in IndividualQuote.objects.filter(status__in=("approved", "quoted"), learner__isnull=False):
        if LearnerSubscription.objects.filter(learner_id=q.learner_id, plan__linked_offer=q.offer,
                                              created_at__gte=q.created_at).exists():
            q.status = "accepted"
            q.save(update_fields=["status"])


class Migration(migrations.Migration):

    dependencies = [
        ('subscriptions', '0004_subscriptionorder_individual_quote'),
        ('admissions', '0012_offer_category_price'),
    ]

    operations = [migrations.RunPython(accept_subscribed_quotes, migrations.RunPython.noop)]
