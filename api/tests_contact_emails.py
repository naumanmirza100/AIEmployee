"""Messages from the public site email the team and confirm to the visitor (core/contact_mail.py, 30 Nov 2026)."""
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from core import contact_mail
from core.models import ContactMessage

TEAM = 'sales@laskontech.com'


def run_now(contact_id, confirm=True):
    return contact_mail.send_contact_emails(contact_id, confirm=confirm)


@override_settings(CONTACT_NOTIFY_EMAIL=TEAM, DEFAULT_FROM_EMAIL='site@example.com', FRONTEND_URL='https://site.test')
class ContactEmailTests(TestCase):
    def setUp(self):
        cache.clear()
        patcher = mock.patch('core.tasks.send_contact_emails.delay', side_effect=run_now)
        self.delay = patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, **fields):
        data = {'fullName': 'Sara Khan', 'email': 'sara@example.com', 'message': 'Can you build our booking app?'}
        data.update(fields)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse('api:submit_contact_form'), data)

    def by_recipient(self):
        return {m.to[0]: m for m in mail.outbox}

    def test_team_gets_the_message_and_reply_goes_to_the_visitor(self):
        res = self.post(phone='+92 300 1234567')
        self.assertEqual(res.status_code, 201)
        team = self.by_recipient()[TEAM]
        self.assertEqual(team.subject, 'Website message from Sara Khan')
        self.assertEqual(team.reply_to, ['sara@example.com'])
        self.assertEqual(team.from_email, 'site@example.com')
        for part in ('Sara Khan', 'sara@example.com', '+92 300 1234567', 'Can you build our booking app?',
                     'https://site.test/admin/dashboard?tab=contact'):
            self.assertIn(part, team.body)

    def test_visitor_confirmation_repeats_nothing_they_typed(self):
        self.post(fullName='Click http://spam.example', message='Buy now at http://spam.example')
        visitor = self.by_recipient()['sara@example.com']
        self.assertEqual(visitor.subject, 'We got your message')
        self.assertEqual(visitor.reply_to, [TEAM])
        self.assertNotIn('spam.example', visitor.body)
        self.assertNotIn('Click', visitor.body)

    def test_complaint_and_titled_message_subjects(self):
        self.post(projectTitle='Complaint')
        self.post(email='ali@example.com', projectTitle='Mobile app')
        subjects = sorted(m.subject for m in mail.outbox if m.to == [TEAM])
        self.assertEqual(subjects, ['Complaint from Sara Khan', 'Website message from Sara Khan: Mobile app'])

    def test_line_breaks_in_the_name_stay_out_of_the_subject(self):
        res = self.post(fullName='Sara\r\nBcc: victim@example.com')
        self.assertEqual(res.status_code, 201)
        team = self.by_recipient()[TEAM]
        self.assertNotIn('\n', team.subject)
        self.assertNotIn('\r', team.subject)
        self.assertEqual(team.bcc, [])

    def test_one_confirmation_an_hour_per_address(self):
        self.post()
        self.post(email='SARA@example.com', message='One more thing')
        to_visitor = [m for m in mail.outbox if m.to[0].lower() == 'sara@example.com']
        self.assertEqual(len(to_visitor), 1)
        self.assertEqual(len([m for m in mail.outbox if m.to == [TEAM]]), 2)
        # An hour later they are confirmed again.
        ContactMessage.objects.update(created_at=ContactMessage.objects.first().created_at - timedelta(hours=2))
        self.post()
        self.assertEqual(len([m for m in mail.outbox if m.to[0].lower() == 'sara@example.com']), 2)

    def test_attachment_is_mentioned_not_sent(self):
        msg = ContactMessage.objects.create(full_name='Sara', email='sara@example.com', message='Brief attached',
                                            attachment_path='contact/brief.pdf')
        run_now(msg.id)
        team = self.by_recipient()[TEAM]
        self.assertIn('attached a file', team.body)
        self.assertEqual(team.attachments, [])

    @override_settings(CONTACT_NOTIFY_EMAIL='')
    def test_no_team_address_still_confirms(self):
        self.post()
        self.assertEqual([m.to for m in mail.outbox], [['sara@example.com']])

    def test_bad_email_sends_nothing(self):
        res = self.post(email='not-an-email')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(mail.outbox, [])
        self.delay.assert_not_called()

    def test_sent_right_away_when_the_worker_cannot_be_reached(self):
        self.delay.side_effect = ConnectionError('no broker')
        res = self.post()
        self.assertEqual(res.status_code, 201)
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ['sales@laskontech.com', 'sara@example.com'])

    def test_team_email_failing_does_not_stop_the_confirmation(self):
        real = contact_mail.team_email

        def broken(contact):
            message = real(contact)
            message.send = mock.Mock(side_effect=OSError('smtp down'))
            return message

        with mock.patch.object(contact_mail, 'team_email', side_effect=broken):
            res = self.post()
        self.assertEqual(res.status_code, 201)
        self.assertEqual([m.to for m in mail.outbox], [['sara@example.com']])

    def test_ten_messages_an_hour_per_visitor(self):
        for i in range(10):
            self.assertEqual(self.post(email=f'v{i}@example.com').status_code, 201)
        res = self.post(email='v10@example.com')
        self.assertEqual(res.status_code, 429)
        self.assertEqual(ContactMessage.objects.count(), 10)
