import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .executors import execute
from .update_client import call, maintenance

logger = logging.getLogger(__name__)


class Worker:
    def __init__(self, store, allow_private=False, runner=execute):
        self.store = store
        self.allow_private = allow_private
        self.runner = runner
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.loop, name="autosign-scheduler", daemon=True)
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="autosign-request")
        self.pending = set()
        self.failed_saves = set()
        self.save_lock = threading.Lock()
        self.execution_failed = threading.Event()
        self.last_tick = 0
        self.notice_thread = threading.Thread(target=self.notify_loop, name='autosign-notices', daemon=True)
        self.next_notice_cleanup = time.monotonic() + 3600
        self.next_update_notice = 0

    def start(self):
        self.store.recover_runs()
        self.thread.start()
        self.notice_thread.start()

    def healthy(self):
        with self.save_lock:
            saving_failed = bool(self.failed_saves)
        return (not saving_failed and not self.execution_failed.is_set()
                and self.thread.is_alive() and time.monotonic() - self.last_tick < 30)

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=5)
        self.notice_thread.join(timeout=17)
        self.pool.shutdown(wait=True, cancel_futures=False)

    def execute(self, run, task):
        try:
            result = self.runner(self.store.spec(task), allow_private=self.allow_private)
        except Exception:
            # Exception strings may contain credentials. Store only a fixed message.
            result = {"ok": False, "status_code": None, "message": "执行异常，请检查任务配置。", "duration_ms": 0}
        # The website may already have accepted the request. Retain its result
        # in this worker slot and retry only the database transaction.
        delay = 1
        while True:
            try:
                self.store.finish(run["id"], result, task_snapshot=task)
            except Exception:
                with self.save_lock:
                    self.failed_saves.add(run["id"])
                logger.error("Could not save result for run %s; retrying the save in %s seconds.", run["id"], delay)
                if self.stop_event.wait(delay):
                    # Keep the running row: startup recovery marks its outcome
                    # unknown rather than replaying this request on shutdown.
                    logger.error("Stopped with an unsaved result for run %s; check website status before retrying.", run["id"])
                    return
                delay = min(delay * 2, 30)
            else:
                with self.save_lock:
                    recovered = run["id"] in self.failed_saves
                    self.failed_saves.discard(run["id"])
                if recovered:
                    logger.warning("Result saved for run %s after a persistence failure.", run["id"])
                return

    def observe_execution(self, run_id, future):
        # Consume every executor outcome, including failures outside the runner
        # guard. Never log exception text: it may contain account credentials.
        if future.cancelled() or future.exception() is not None:
            self.execution_failed.set()
            logger.error("Execution worker failed for run %s; scheduling paused, inspect service health.", run_id)

    def notify_loop(self):
        while not self.stop_event.wait(3):
            try:
                self.notify_tick()
            except Exception:
                logger.error('Could not process the notification inbox.')

    def notify_tick(self):
        if maintenance():
            return
        now = time.monotonic()
        if now >= self.next_update_notice:
            self.next_update_notice = now + 60
            status = call('status', timeout=3)
            if maintenance():
                return
            self.store.activity.record_update(status)
        if now >= self.next_notice_cleanup:
            with self.store.connect() as db:
                self.store.activity.expire(db)
            self.next_notice_cleanup = now + 3600
        if not maintenance():
            self.store.activity.send_next()

    def loop(self):
        while not self.stop_event.is_set():
            try:
                self.pending = {f for f in self.pending if not f.done()}
                if not self.execution_failed.is_set() and not maintenance():
                    self.store.enqueue_due()
                while (len(self.pending) < 3 and not self.stop_event.is_set()
                       and not self.execution_failed.is_set() and not maintenance()):
                    job = self.store.claim_next()
                    if job is None:
                        break
                    try:
                        future = self.pool.submit(self.execute, *job)
                    except Exception:
                        self.execution_failed.set()
                        logger.error("Could not start execution worker for run %s; scheduling paused, inspect service health.", job[0]["id"])
                        break
                    self.pending.add(future)
                    future.add_done_callback(lambda completed, run_id=job[0]["id"]: self.observe_execution(run_id, completed))
                self.last_tick = time.monotonic()
            except Exception:
                logger.error("Scheduler iteration failed; inspect database availability.")
            self.stop_event.wait(1)
