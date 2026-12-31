import time
import logging
from threading import Event, Thread
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone
from crm.models import AssistantRun
from crm.services.assistant import claim, process, recover_stale
from crm.services.assistant_notifications import scan
from crm.services.assistant_memory import index_pending


class Command(BaseCommand):
    help='Run the durable assistant queue. Use --once for one queue check; default is a persistent worker.'

    def add_arguments(self,parser):
        parser.add_argument('--once',action='store_true')
        parser.add_argument('--notifications',action='store_true',help='Also collect proactive notifications and send opted-in digests.')

    def handle(self,*args,**options):
        last_scan=0
        while True:
            close_old_connections()
            recover_stale()
            run_id=claim()
            if run_id:
                stopped=Event()
                def heartbeat():
                    while not stopped.wait(30):
                        try:
                            close_old_connections()
                            AssistantRun.objects.filter(pk=run_id,status='running').update(updated_at=timezone.now())
                        except Exception:
                            logging.getLogger(__name__).exception('Assistant heartbeat failed')
                        finally:
                            close_old_connections()
                lease=Thread(target=heartbeat,daemon=True)
                lease.start()
                try:
                    process(run_id)
                finally:
                    stopped.set()
                    lease.join(timeout=2)
            if options['notifications'] and time.monotonic()-last_scan>300:
                scan()
                try:
                    index_pending()
                except Exception:
                    self.stderr.write('Memory indexing unavailable; lexical retrieval remains available.')
                last_scan=time.monotonic()
            if options['once']: break
            if not run_id: time.sleep(2)
