"""Envoi de notifications multi-canaux.

Les canaux SMS / WhatsApp / push sont journalisés (stub) : brancher ici le
fournisseur réel (Orange SMS API, Twilio, FCM/Expo Push...).

Toutes les alertes sont paramétrables depuis l'admin (AlertSetting) : activation et canaux de
diffusion. Un réglage propre à l'auto-école du destinataire prime sur le réglage global (school=null) ;
en l'absence de tout réglage, les canaux par défaut du code appelant (DEFAULT_ALERT_CHANNELS) s'appliquent.
"""
import logging

from django.core.mail import send_mail

from . import push
from .messaging import is_configured, send_text
from .models import DEFAULT_ALERT_CHANNELS, AlertSetting, Notification

logger = logging.getLogger("akwaba.notify")


class _Safe(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def _render(setting, title, message, name=""):
    """Applique le modèle de message configuré par l'admin (variables {titre} {message} {nom}) ; texte d'origine sinon."""
    if setting is None or not (setting.subject or setting.body):
        return title, message
    ctx = _Safe(titre=title, message=message, nom=name)
    try:
        return ((setting.subject or "{titre}").format_map(ctx), (setting.body or "{message}").format_map(ctx))
    except (ValueError, IndexError, KeyError, AttributeError):
        return title, message


def _get_setting(event, school_id):
    qs = AlertSetting.objects.filter(event=event)
    return (qs.filter(school_id=school_id).first() if school_id else None) or qs.filter(school__isnull=True).first()


def _resolve_channels(user, event, fallback):
    setting = _get_setting(event, getattr(user, "school_id", None))
    if setting is None:
        return tuple(fallback), True, None
    return tuple(setting.channels or []), setting.is_active, setting


def notify(user, event, title, message="", channels=("inapp",), external_message=None, use_settings=True,
           whatsapp_template=None, ref="", mirror_inapp=True):
    """`external_message` : texte envoyé par e-mail / SMS / WhatsApp à la place de `message` (qui reste celui de la
    notification affichée dans l'application). Sert aux liens de paiement sur le site : les applications des stores
    ne doivent pas renvoyer vers un autre moyen d'achat, mais un message hors de l'application le peut.

    Tout message parti par e-mail / SMS / WhatsApp a aussi sa copie « Application » (`mirror_inapp`), pour que
    l'apprenant le retrouve dans ses notifications (site et mobile). Les lignes des autres canaux ne servent
    que de journal d'envoi : elles sont créées déjà lues et ne sont pas listées par défaut."""
    if user is None:
        return []
    if use_settings:
        channels, active, setting = _resolve_channels(user, event, channels or DEFAULT_ALERT_CHANNELS.get(event, ("inapp",)))
    else:   # envoi manuel (ex. relance groupée du secrétariat) : les canaux choisis par l'expéditeur s'appliquent tels quels
        channels, active, setting = tuple(channels or ()), True, None
    if not active or not channels:
        return []
    name = getattr(user, "first_name", "")
    raw_title = title
    title, message = _render(setting, raw_title, message, name)
    outside = _render(setting, raw_title, external_message, name)[1] if external_message else message
    created, external = [], []
    for ch in channels:
        if ch == "inapp":
            continue
        text = outside
        status = "sent"
        try:
            if ch == "email" and user.email:
                send_mail(title, text, None, [user.email], fail_silently=True)
            elif ch in ("sms", "whatsapp"):
                ok = send_text(ch, getattr(user, "phone", ""), f"{title}\n{text}".strip(),
                               template=whatsapp_template if ch == "whatsapp" else None)
                # "logged" : aucun fournisseur réglé (message seulement journalisé) ; "failed" : refusé ou numéro absent
                status = "sent" if ok else ("failed" if is_configured(ch) or not getattr(user, "phone", "") else "logged")
            elif ch == "push":
                # texte de l'application (sans lien de paiement) ; un appui ouvre l'écran concerné
                text = message
                status = push.send(user, title, message, event=event)
        except Exception:  # pragma: no cover
            status = "failed"
        created.append(Notification.objects.create(
            user=user, channel=ch, event=event, title=title, message=text, status=status, ref=ref, is_read=True))
        if ch in ("email", "sms", "whatsapp", "push") and status != "failed":
            external.append(ch)
    if "inapp" in channels or (mirror_inapp and external):
        row = Notification.objects.create(user=user, channel="inapp", event=event, title=title, message=message,
                                          ref=ref, sent_via=",".join(external))
        if "inapp" in channels:
            created.insert(0, row)
    return created


def inapp_copy(user, event, title, message, ref="", sent_via=()):
    """Copie « Application » d'un message envoyé hors du compte (ex. devis envoyé à l'adresse du formulaire)."""
    if user is None:
        return None
    return Notification.objects.create(user=user, channel="inapp", event=event, title=title, message=message,
                                       ref=ref, sent_via=",".join(sent_via))


def notify_contact(event, title, message, email="", phone="", school_id=None, channels=("email", "whatsapp")):
    """Alerte envoyée à un contact qui n'a pas (encore) de compte (ex. auteur d'une demande de devis).
    Mêmes réglages d'activation et de canaux (AlertSetting) que notify() ; aucune ligne Notification (pas d'utilisateur)."""
    setting = _get_setting(event, school_id)
    if setting is not None:
        if not setting.is_active:
            return []
        channels = tuple(setting.channels or [])
        title, message = _render(setting, title, message)
    sent = []
    for ch in channels:
        if ch == "email" and email:
            send_mail(title, message, None, [email], fail_silently=True)
            sent.append(ch)
        elif ch in ("sms", "whatsapp") and phone:
            send_text(ch, phone, f"{title}\n{message}".strip())
            sent.append(ch)
    return sent
