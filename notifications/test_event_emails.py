"""Which events also send an email, and what is in it."""

from django.core import mail
from django.test import override_settings

from jobs.test_printer_stage_advance import PrinterStageAdvanceTests as Base
from notifications.fanout import EVENT_AUDIENCES, EVENT_EMAILS, emit_event


@override_settings(FRONTEND_URL="https://printy.example", EMAIL_OUTBOX_SEND_ASYNC=False)
class EventEmailTests(Base):
    # Only the fixtures are shared; the inherited tests already run in their own class.
    for _name in [name for name in dir(Base) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    def _emit(self, event, job=None, request=None, actor=None, **extra):
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            emit_event(event, managed_job=job, quote_request=request, actor=actor, extra={"cycle": event, **extra})
        return {message.to[0]: message for message in mail.outbox}

    def test_every_email_belongs_to_the_audience_of_its_event(self):
        for event, roles in EVENT_EMAILS.items():
            self.assertLessEqual(set(roles), set(EVENT_AUDIENCES[event]), event)

    def test_dispatched_parcel_is_emailed_to_the_client_with_a_link(self):
        job = self._job()
        sent = self._emit("delivered", job=job, actor=self.printer)
        self.assertEqual(list(sent), [self.buyer.email])
        message = sent[self.buyer.email]
        self.assertEqual(message.subject, "Printy: Job dispatched")
        self.assertIn("handover code", message.body)
        self.assertIn(f"https://printy.example/app/buyer/orders/{job.id}", message.body)
        self.assertNotIn(self.shop.name, message.body)

    def test_the_same_event_is_emailed_once_and_quiet_events_never(self):
        job = self._job()
        self.assertEqual(set(self._emit("payment_confirmed", job=job)), {self.buyer.email, self.manager.email})
        self.assertEqual(self._emit("payment_confirmed", job=job), {})
        self.assertEqual(self._emit("printing_started", job=job), {})

    def test_declined_request_tells_the_client_why(self):
        request = self._job().source_quote_request
        request.assigned_manager = self.manager
        request.save(update_fields=["assigned_manager"])
        sent = self._emit("quote_declined", request=request, actor=self.manager, reason="We cannot print on wood.")
        self.assertEqual(list(sent), [self.buyer.email])
        self.assertIn("Reason: We cannot print on wood.", sent[self.buyer.email].body)
