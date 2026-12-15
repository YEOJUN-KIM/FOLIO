"""Opt-in deadline for maintenance reads; ordinary requests keep their policy."""
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic


class RequestBudgetExceeded(Exception):
    """Yield maintenance work, without treating a partial response as evidence."""


current_budget = ContextVar('toss_request_budget', default=None)
# Optional observer of every parsed 2xx JSON body: callable(url, payload). Lets a caller inspect the ORIGINAL response
# (e.g. raw timestamp spelling) that the shared parser would otherwise convert. Context-local: other threads never see it.
current_payload_tap = ContextVar('toss_payload_tap', default=None)
MAX_BUDGETED_BODY_BYTES = 4 * 1024 * 1024


class RequestBudget:
    def __init__(self, seconds, pages, max_requests=None, abort=None):
        if seconds <= 0 or pages < 1 or (max_requests is not None and max_requests < 1):
            raise ValueError('A positive maintenance budget is required')
        self.max_requests = max_requests      # optional hard cap on real HTTP attempts (retries included)
        self.abort = abort                    # optional callable: True -> no further HTTP attempt (shutdown / ownership lost)
        self.started = monotonic()
        self.seconds = seconds
        self.deadline = self.started + seconds
        self.max_pages = pages
        self.pages = 0
        self.requests = 0
        self.wait_seconds = 0.0
        self.last_error = None

    def remaining(self):
        value = self.deadline - monotonic()
        if value <= 0:
            raise RequestBudgetExceeded('time_budget')
        return value

    def reserve_request(self):
        """Called right before every real HTTP attempt (transport retries and token calls included)."""
        self.remaining()
        if self.abort is not None and self.abort():
            raise RequestBudgetExceeded('aborted')
        if self.max_requests is not None and self.requests >= self.max_requests:
            raise RequestBudgetExceeded('request_budget')

    def page(self):
        self.remaining()
        if self.pages >= self.max_pages:
            raise RequestBudgetExceeded('page_budget')
        self.pages += 1

    @contextmanager
    def activate(self):
        token = current_budget.set(self)
        try:
            yield
        finally:
            current_budget.reset(token)


def check_wait(seconds):
    budget = current_budget.get()
    if budget is not None and seconds >= budget.remaining():
        raise RequestBudgetExceeded('wait_exceeds_time_budget')


def request_wait(waiter, seconds):
    check_wait(seconds)
    started = monotonic()
    try:
        waiter.wait(seconds)
    finally:
        budget = current_budget.get()
        if budget is not None:
            budget.wait_seconds += monotonic() - started


@contextmanager
def request_lock(lock):
    budget = current_budget.get()
    if budget is None:
        lock.acquire()
    elif not lock.acquire(timeout=budget.remaining()):
        raise RequestBudgetExceeded('lock_time_budget')
    try:
        yield
    finally:
        lock.release()
