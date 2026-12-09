"""Single-process background worker for device offline reconciliation."""

import math
import threading
import weakref

from sqlalchemy.exc import SQLAlchemyError

from database.extensions import db, socketio
from services.device.monitoring import reconcile_offline_devices

_worker = None
_worker_lock = threading.Lock()


class DeviceReconciliationWorker:
    """Run the existing reconciliation service at a non-overlapping interval."""

    def __init__(self, app, *, interval_seconds, socketio_extension=socketio):
        if not math.isfinite(interval_seconds) or interval_seconds <= 0:
            raise ValueError("interval_seconds must be a positive finite number")
        self._app_ref = weakref.ref(app)
        self._interval_seconds = interval_seconds
        self._socketio = socketio_extension
        self._stop_event = threading.Event()
        self._thread = None
        self._lock = threading.Lock()

    @property
    def is_running(self):
        with self._lock:
            return (
                self._thread is not None
                and self._thread.is_alive()
                and not self._stop_event.is_set()
            )

    def belongs_to(self, app):
        return self._app_ref() is app

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._thread = self._socketio.start_background_task(self._run)
            return True

    def stop(self, timeout=None):
        self._stop_event.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        return thread is None or not thread.is_alive()

    def _run(self):
        while not self._stop_event.wait(self._interval_seconds):
            app = self._app_ref()
            if app is None:
                return

            try:
                with app.app_context():
                    try:
                        changed = reconcile_offline_devices(
                            app.config["DEVICE_HEARTBEAT_TIMEOUT_SECONDS"]
                        )
                        if changed:
                            app.logger.info(
                                "Automatic device reconciliation marked %d device(s) offline.",
                                changed,
                            )
                    except SQLAlchemyError as error:
                        db.session.rollback()
                        app.logger.error(
                            "Automatic device reconciliation failed (%s).",
                            type(error).__name__,
                        )
                    except Exception as error:
                        db.session.rollback()
                        app.logger.error(
                            "Automatic device reconciliation failed (%s).",
                            type(error).__name__,
                        )
                    finally:
                        db.session.remove()
            except Exception as error:
                # An app-context or teardown failure must not permanently end the
                # worker; the next interval may recover once the underlying issue clears.
                app.logger.error(
                    "Automatic device reconciliation iteration failed (%s).",
                    type(error).__name__,
                )


def start_reconciliation_worker(app, *, socketio_extension=socketio):
    """Start the process worker, returning it if this app already owns it."""
    global _worker
    with _worker_lock:
        if _worker is not None and _worker.is_running:
            if _worker.belongs_to(app):
                return _worker
            raise RuntimeError(
                "A device reconciliation worker is already running in this process"
            )
        if _worker is not None:
            _worker.stop()
        interval = float(app.config["DEVICE_RECONCILIATION_INTERVAL_SECONDS"])
        _worker = DeviceReconciliationWorker(
            app,
            interval_seconds=interval,
            socketio_extension=socketio_extension,
        )
        _worker.start()
        return _worker


def stop_reconciliation_worker(app, timeout=None):
    """Stop the process worker if it belongs to this app."""
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.belongs_to(app):
            return True
        stopped = _worker.stop(timeout)
        if stopped:
            _worker = None
        return stopped


def is_reconciliation_worker_running(app):
    with _worker_lock:
        return _worker is not None and _worker.belongs_to(app) and _worker.is_running
