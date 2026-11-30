"""Emails for messages sent from the public site: the "Message us" box, the Contact page form and the complaint form
(all three post to /api/contact).

Until 30 Nov 2026 a message was only stored (Admin → Contact messages). Nobody was told and the visitor got nothing
back, so the project manager found that email "is not working" on the home page. Now:

- the team gets each message at CONTACT_NOTIFY_EMAIL (sales@laskontech.com), and Reply goes to the visitor;
- the visitor gets a short "we got your message", at most once an hour per address.

The confirmation never repeats anything the visitor typed (not even the name), so the form can't be used to send
someone else a message of the sender's choosing.
"""
import logging
from datetime import timedelta, timezone as dt_timezone

from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

ADMIN_PATH = '/admin/dashboard?tab=contact'
CONFIRMATION_GAP = timedelta(hours=1)


def _one_line(value, limit):
    """Header-safe: no line breaks (a header can't carry them), and short."""
    text = ' '.join(str(value or '').split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _from_email():
    return getattr(settings, 'DEFAULT_FROM_EMAIL', '') or 'noreply@example.com'


def team_address():
    return (getattr(settings, 'CONTACT_NOTIFY_EMAIL', '') or '').strip()


def team_email(contact):
    from core.notification_settings import frontend_url
    name = _one_line(contact.full_name, 60) or 'a visitor'
    topic = _one_line(contact.project_title, 80)
    if topic.lower() == 'complaint':
        subject = f'Complaint from {name}'
    elif topic:
        subject = f'Website message from {name}: {topic}'
    else:
        subject = f'Website message from {name}'
    sent = contact.created_at.astimezone(dt_timezone.utc).strftime('%d %b %Y, %H:%M UTC')
    lines = [
        'Someone sent a message from the website.',
        '',
        f'Name: {contact.full_name}',
        f'Email: {contact.email}',
    ]
    if contact.phone:
        lines.append(f'Phone: {contact.phone}')
    if topic:
        lines.append(f'Subject: {contact.project_title}')
    lines += [f'Sent: {sent}', '', 'Message:', contact.message or '(empty)', '']
    if contact.attachment_path:
        lines += ['They attached a file. Open it from the message in the admin dashboard.', '']
    admin = frontend_url(ADMIN_PATH)
    lines.append('Reply to this email to answer them.'
                 + (f' The message is also in the admin dashboard: {admin}' if admin else ''))
    return EmailMessage(subject=subject[:200], body='\n'.join(lines), from_email=_from_email(),
                        to=[team_address()], reply_to=[contact.email])


def visitor_email(contact):
    team = team_address()
    body = '\n'.join([
        'Hello,',
        '',
        'Thank you for contacting Pay Per Project. We got your message and will reply to this email address.',
        '',
        "If you didn't send a message on our website, you can ignore this email.",
        '',
        'Pay Per Project',
    ] + ([team] if team else []))
    return EmailMessage(subject='We got your message', body=body, from_email=_from_email(), to=[contact.email],
                        reply_to=[team] if team else None)


def confirmed_recently(contact):
    """Did this address already send a message in the last hour? Then it already has a confirmation."""
    from core.models import ContactMessage
    return (ContactMessage.objects
            .filter(email__iexact=contact.email, created_at__gte=contact.created_at - CONFIRMATION_GAP,
                    pk__lt=contact.pk)
            .exists())


def send_contact_emails(contact_id, confirm=True):
    """Send both emails (the worker's half). Each is tried on its own, so one failing doesn't stop the other."""
    from core.models import ContactMessage
    contact = ContactMessage.objects.filter(pk=contact_id).first()
    if contact is None:
        return {'team': False, 'visitor': False}
    sent = {'team': False, 'visitor': False}
    if team_address():
        try:
            sent['team'] = bool(team_email(contact).send())
        except Exception:
            logger.exception('Could not email the team about contact message %s', contact_id)
    if confirm and contact.email and not confirmed_recently(contact):
        try:
            sent['visitor'] = bool(visitor_email(contact).send())
        except Exception:
            logger.exception('Could not send the confirmation for contact message %s', contact_id)
    return sent


def queue_contact_emails(contact_id):
    """After the message is saved: through the worker when there is one, otherwise right away."""
    def queue():
        try:
            from core.tasks import send_contact_emails as task
            task.delay(contact_id)
        except Exception:
            logger.warning('Could not queue the contact emails; sending them now', exc_info=True)
            send_contact_emails(contact_id)

    transaction.on_commit(queue)
