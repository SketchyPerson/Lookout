#!/usr/bin/env python3
"""Tiny helper for running blocking work (IMAP/SMTP) off the UI thread.

``run_async`` starts a daemon :class:`QThread` and wires its results back
onto the GUI thread via signals, so dialogs never freeze while the network
is doing its thing.

Lifecycle note
--------------
Both the ``QThread`` and its ``_Worker`` wrapper must stay alive (Python
references) for as long as the background thread is running.  If a wrapper
is garbage-collected mid-flight, PyQt5 destroys the underlying C++ object
while the thread is still using it and Qt aborts the process.  ``_LIVE``
holds both until ``QThread.finished`` fires; that cleanup is marshalled
back onto the GUI thread (via :class:`_CleanupContext`) so the C++
objects are always destroyed there, never from the dying worker thread.
"""

from PyQt5.QtCore import QObject, QThread, pyqtSignal, pyqtSlot

# Maps in-flight QThread -> its _Worker, keeping both wrappers alive.
_LIVE = {}


class _CleanupContext(QObject):
    """Lives on the GUI thread; receives cleanup requests via queued signals."""

    @pyqtSlot()
    def _cleanup(self):
        # Runs on the GUI thread via a queued connection; sender() is the
        # QThread that just finished, per the connection that fired.
        thread = self.sender()
        _LIVE.pop(thread, None)


_cleanup_ctx = _CleanupContext()


class _Worker(QObject):
    finished = pyqtSignal(object)
    failed = pyqtSignal(object)  # carries the Exception, not a string

    def __init__(self, func, args, kwargs):
        super().__init__()
        self._func = func
        self._args = args
        self._kwargs = kwargs

    def run(self):
        try:
            self.finished.emit(self._func(*self._args, **self._kwargs))
        except Exception as exc:  # noqa: BLE001 - report to the UI
            self.failed.emit(exc)


def run_async(func, on_done, on_error, *args, **kwargs):
    """Run ``func(*args)`` on a background thread.

    ``on_done(result)`` / ``on_error(exception)`` are invoked on the GUI
    thread (the exception object, so callers can classify it — see
    :func:`lookout.net.is_network_error`).  Returns the QThread so callers
    can keep a reference alive if they want to wait on it.
    """
    thread = QThread()
    worker = _Worker(func, args, kwargs)
    worker.moveToThread(thread)
    _LIVE[thread] = worker
    thread.finished.connect(_cleanup_ctx._cleanup)
    thread.started.connect(worker.run)
    worker.finished.connect(on_done)
    worker.failed.connect(on_error)
    worker.finished.connect(thread.quit)
    worker.failed.connect(thread.quit)
    worker.finished.connect(worker.deleteLater)
    worker.failed.connect(worker.deleteLater)
    thread.start()
    return thread