"""Notifications push vers les téléphones (application fermée comprise).

Les jetons sont des jetons Expo (« ExponentPushToken[...] ») : le service Expo remet le message à Firebase Cloud
Messaging pour Android et à APNs pour iOS. Les clés Firebase (compte de service FCM v1) et Apple sont déposées
sur EAS, pas sur ce serveur. PUSH_PROVIDER=log (défaut) : rien ne part, les messages sont seulement journalisés.

Jamais de lien de paiement dans une push : elle fait partie de l'application (règles Apple 3.1.3 et Google Play).
Un appui ouvre l'écran indiqué par `data.screen` dans l'application.

Envoi groupé : dans un bloc `with batch():`, les messages sont mis en file puis envoyés par paquets de 100
(limite du service Expo) à la sortie du bloc, au lieu d'un appel réseau par apprenant.
"""
import json
import logging
import threading
import urllib.request
from contextlib import contextmanager

from django.conf import settings

logger = logging.getLogger("akwaba.push")
EXPO_URL = "https://exp.host/--/api/v2/push/send"
CHUNK = 100
_local = threading.local()

# Écran ouvert dans l'application au toucher de la notification, selon l'évènement
SCREENS = {
    "installment_due_soon": "Finance", "installment_late": "Finance", "payment_reminder": "Finance",
    "payment_confirmed": "Finance", "payment_received": "Finance", "payment_failed": "Finance", "invoice_unpaid": "Finance",
    "schedule_settled": "Finance",
    "subscription_expiring": "Subscription", "subscription_suspended": "Subscription", "subscription_active": "Subscription",
    "subscription_failed": "Subscription",
    "quote_quoted": "MyQuotes", "quote_approved": "MyQuotes", "quote_rejected": "MyQuotes", "quote_correction": "MyQuotes",
    "new_lesson": "Planning", "planning_change": "Planning", "certificate_ready": "Certificates",
}


def is_configured():
    return settings.PUSH_PROVIDER.lower() == "expo"


def tokens_for(user):
    from .models import PushDevice
    return list(PushDevice.objects.filter(user=user, is_active=True).values_list("token", flat=True))


def has_device(user):
    from .models import PushDevice
    return PushDevice.objects.filter(user=user, is_active=True).exists()


def send(user, title, body, event="", data=None, notification_id=None):
    """Push vers tous les téléphones actifs de l'utilisateur. Retourne "sent", "logged" (aucun fournisseur réglé)
    ou "failed" (aucun téléphone enregistré)."""
    tokens = tokens_for(user)
    if not tokens:
        return "failed"
    payload = {"screen": SCREENS.get(event, "Notifications"), "event": event, **(data or {})}
    if notification_id:
        payload["notification_id"] = notification_id
    msgs = [{"to": t, "title": title[:120], "body": body[:500], "data": payload, "sound": "default",
             "priority": "high", "channelId": "default"} for t in tokens]
    if not is_configured():
        logger.info("[push] -> %s : %s", user.pk, title)
        return "logged"
    queue = getattr(_local, "queue", None)
    if queue is not None:
        queue.extend(msgs)
        return "sent"
    deliver(msgs)
    return "sent"


@contextmanager
def batch():
    """Regroupe les push du bloc en quelques appels réseau (paquets de 100)."""
    if getattr(_local, "queue", None) is not None:   # bloc imbriqué : la file du bloc parent sert
        yield
        return
    _local.queue = []
    try:
        yield
    finally:
        queue, _local.queue = _local.queue, None
        if queue:
            deliver(queue)


def deliver(msgs):
    """Envoi au service Expo, par paquets. Les jetons devenus invalides (application désinstallée) sont désactivés."""
    from .models import PushDevice
    dead, ok = [], 0
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if settings.EXPO_ACCESS_TOKEN:
        headers["Authorization"] = f"Bearer {settings.EXPO_ACCESS_TOKEN}"
    for i in range(0, len(msgs), CHUNK):
        part = msgs[i:i + CHUNK]
        try:
            req = urllib.request.Request(EXPO_URL, data=json.dumps(part).encode(), headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310 (URL fixe)
                tickets = json.loads(r.read().decode("utf-8", "replace")).get("data", [])
        except Exception as exc:  # réseau, quota… : on journalise sans bloquer l'envoi des autres canaux
            logger.warning("[push] échec d'envoi de %s message(s) : %s", len(part), exc)
            continue
        for msg, t in zip(part, tickets):
            if t.get("status") == "ok":
                ok += 1
            elif (t.get("details") or {}).get("error") == "DeviceNotRegistered":
                dead.append(msg["to"])
            else:
                logger.warning("[push] refusé : %s", t.get("message"))
    if dead:
        PushDevice.objects.filter(token__in=dead).update(is_active=False)
    return ok
