"""The sandbox runner: a separate process that runs the user's traced block.

Binds a Unix socket and serves: each connection delivers the request (a
``Payload``); the runner deserializes and executes it with ``execute.run``, which
drives the exchange with the messages in ``messages.py``. The process calls
`build` once before it serves — in the runner, never on the host — which
replaces the nnsight methods that assume the model is in this process. What the
process provides is separation from the model actor and a fresh process per
request. It is not hardened (no seccomp, rlimits or filesystem jail), with one
exception: where the deployment names an egress proxy, the process is started
through `egress.py` and has no network but the door to that proxy.

A pool does not start each runner from nothing: it starts one *template*, which
builds what every runner needs and forks a runner per request
(`serve_template`).

Run standalone:
    python -m ndif.services.ray.sandbox.runner <socket> <parent pid> runner|template [model_key]
"""

import contextlib
import gc
import os
import signal
import socket
import sys
import threading
import time
import traceback

from ..deployments.modeling.util import set_process_limits
from . import adapters, execute, meta
from .messages import Payload, Print
from .wire import Link, recv_frame, send_frame

_PARENT_POLL_S = 1.0


def die_with_parent(parent: int) -> None:
    """Exit when ``parent``, the process that started this one, goes away.

    Without this a runner outlives its actor. The graceful paths already stop it
    (``cleanup`` -> ``discard_sandbox`` after every request, ``interrupt`` on a
    timeout or cancel), but eviction is ``ray.kill(no_restart=True)`` and an
    unrecoverable-CUDA restart is ``ray.kill(no_restart=False)`` — both SIGKILL
    the actor, so no Python cleanup of any kind runs. A runner executing a
    runaway block at that moment is orphaned and keeps spinning at 100% of a
    core until the container restarts, invisible to ``ndif status`` because its
    deployment is gone. Re-queueing leaks one of these per eviction.

    Polling ``getppid`` rather than ``prctl(PR_SET_PDEATHSIG)``: that signal
    fires when the parent **thread** exits, not the parent process, and the pool
    warms every runner on a short-lived ``threading.Thread`` (``host.Pool.refill``)
    while ``acquire`` spawns from the per-request execution thread. Armed with
    prctl, every runner is killed seconds after it is created and the whole
    sandbox path fails with connection-refused.

    A daemon thread costs nothing and is thread-agnostic. A pure-Python runaway
    block still yields the GIL on the interpreter's switch interval, so the
    watchdog keeps getting scheduled while user code spins.

    ``parent`` is the pid the parent passed in, not ``getppid()`` read here. This
    runs after the imports, over a second into the process, and a parent that
    died in that second has already been replaced by init. Read here, init
    would be "the parent" and be watched forever, and a runner the pool started
    just before its actor died would idle in ``accept`` for good.
    """

    def watch() -> None:
        # Reparented (to init, or to whatever subreaper claims us) means the
        # parent is gone.
        while os.getppid() == parent:
            time.sleep(_PARENT_POLL_S)
        os._exit(1)

    threading.Thread(target=watch, daemon=True, name="die-with-parent").start()


#: Start CUDA while a runner waits in the pool rather than in its request. It
#: saves the request ~0.45 s (A100) and holds the CUDA context's GPU memory
#: (~0.5 GB) for every waiting runner, which is why it is off by default.
PRELOAD_CUDA = os.environ.get("NDIF_SANDBOX_PRELOAD_CUDA", "").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)


#: The card the model starts on, in this process's numbering (`host.spawn`).
CUDA_DEVICE = int(os.environ.get("NDIF_SANDBOX_CUDA_DEVICE", "0"))


def preload_cuda() -> None:
    """Start CUDA on the card the model starts on, and make it this process's
    current card, so the request's first CUDA calls land where CUDA already is.

    The first thing a request does with CUDA is ``request_dtype``'s autocast
    asking whether the card supports bf16, so that is asked here too, and one
    small tensor is made, so the first one the block makes is not the first
    this process allocates.
    """
    import torch

    if not torch.cuda.is_available():
        return
    try:
        torch.cuda.set_device(CUDA_DEVICE)
        torch.cuda.is_bf16_supported()
        torch.ones(2, device="cuda").add_(1)
    except Exception as error:
        # A card with no room for another context, most likely. The runner
        # still serves: its request starts CUDA itself, or never needs it.
        print(
            f"runner: could not start CUDA early ({error!r})",
            file=sys.stderr,
            flush=True,
        )


class Writer:
    """Forwards the user's stdout to the host as `Print` messages, one per complete
    line (like the in-process ``LogStream``) so a lone ``"\\n"`` from ``print``
    doesn't become an empty LOG. ``flush`` drains a trailing partial line.

    """

    def __init__(self, connection):
        self.connection = connection
        self.buffer = ""

    def write(self, text):
        self.buffer += text
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            self.connection.send(Print(line))
        return len(text)

    def flush(self):
        if self.buffer:
            self.connection.send(Print(self.buffer))
            self.buffer = ""


def build(model_key: "str | None") -> None:
    """What a runner process does once before it serves, and a forked runner
    inherits.

    Replaces the nnsight methods that assume the model is in this process, then
    builds the *meta* model of the checkpoint ``model_key``, so a request's
    module / tokenizer ids resolve to real weightless objects here. It runs
    **before the socket binds**, so a host that can connect is a host whose
    runner is genuinely ready — the pool's readiness wait covers the build.
    Without a key those ids resolve to ``None``, which is what a standalone
    runner gets.

    Last, it takes everything the build left in memory out of the garbage
    collector's reach (``gc.freeze``). None of it is garbage, and a full
    collection that walks it takes ~90 ms, which otherwise lands in the middle
    of some request. In a template it also keeps a collection in a forked
    runner from writing to pages the fork shares with it.

    A build that fails is reported and then ignored, on purpose. The map is an
    optimization: with none, every id resolves to ``None`` and the runner serves
    requests exactly as it did before meta models existed. Raising here instead
    would kill the process before it binds, which `Pool.refill` swallows on its
    warm thread — so one unbuildable checkpoint would present as every request
    waiting out `acquire`'s 30s timeout with nothing in the actor's log.
    """
    # Before anything else: from here on, a model call in this process goes
    # to the host over the socket.
    adapters.install()
    if model_key is not None:
        try:
            meta.load_meta_model(model_key)
        except Exception as error:
            print(
                f"runner: no meta model for {model_key!r} ({error!r}); "
                "module and tokenizer ids will resolve to None",
                file=sys.stderr,
                flush=True,
            )
    gc.freeze()


def listen(path: str) -> socket.socket:
    if os.path.exists(path):
        os.unlink(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    sock.listen()
    return sock


class Runner:
    """Serves user code over a Unix socket, one request for each connection."""

    def __init__(self, path: str):
        self.path = path
        if PRELOAD_CUDA:
            preload_cuda()
        self.socket = listen(path)

    def serve(self):
        while True:
            sock, _ = self.socket.accept()
            try:
                self.handle(Link(sock, first=1))
            except Exception as error:
                # A failing exchange must not kill the loop.
                print(f"runner: {error}", file=sys.stderr, flush=True)
            finally:
                sock.close()

    def handle(self, link):
        # The host sends the request (a `Payload`); deserialize and run it here
        # (execute.run reports its own End or Failed). All stdout *and stderr* from the
        # traced block is forwarded to the host as `Print` messages — stderr because
        # that is where `warnings.warn` goes, and a warning only the runner sees is
        # a warning nobody reads. Separate writers so their partial lines don't
        # interleave.
        try:
            payload = link.receive(Payload)
        except ConnectionError:
            # `spawn` probes the socket to learn this process is up, by
            # connecting and closing again.
            return
        set_process_limits(payload.gpu_mem_bytes_by_id)
        adapters.serve(link)
        with contextlib.redirect_stdout(Writer(link)):
            with contextlib.redirect_stderr(Writer(link)):
                execute.run(
                    link, payload.blob, payload.compress, payload.dtype, payload.env
                )


def serve_template(path: str, parent: int) -> None:
    """Fork a runner for each request, from a process that has already built.

    A runner started from nothing takes ~4 s, nearly all of it imports and the
    meta model. A fork of a process that has done both is ready in ~30 ms. So a pool
    keeps one of these (``host.Template``), and it answers two commands on its
    socket:

    * ``fork <path>``: fork a runner that serves at ``<path>``. The reply is its pid.
    * ``kill <pid>``: SIGKILL a runner this process forked. No reply.

    Exited runners are reaped here, and only between commands, so a pid this is
    told to kill is still this process's child: never a pid the system has
    handed to something else.

    Between commands is also where this process checks that ``parent`` is still
    there, once a second. A runner watches from a thread (`die_with_parent`),
    because its main thread runs the block. This process has one thread, which
    is what makes its forks safe: a fork copies a lock another thread holds and
    not the thread that would release it.

    A child forked after its parent opened the GPU driver cannot use CUDA. A
    model's own code can open it while the meta model builds, so a template
    that finds it open exits, and the pool starts runners from nothing instead.
    """
    if cuda_started():
        sys.exit("runner template: building the meta model started CUDA; not forking")
    listener = listen(path)
    listener.settimeout(_PARENT_POLL_S)
    template = os.getpid()
    children: "set[int]" = set()
    while True:
        reap(children)
        try:
            sock, _ = listener.accept()
        except TimeoutError:
            if os.getppid() != parent:
                sys.exit(1)
            continue
        try:
            command, _, argument = bytes(recv_frame(sock)).decode().partition(" ")
            if command == "fork":
                pid = os.fork()
                if pid == 0:
                    listener.close()
                    sock.close()
                    serve_forked(argument, template)
                children.add(pid)
                send_frame(sock, str(pid).encode())
            elif command == "kill" and int(argument) in children:
                os.kill(int(argument), signal.SIGKILL)
        except ConnectionError:
            pass  # `spawn`'s readiness probe connects and says nothing
        except Exception as error:
            print(f"runner template: {error!r}", file=sys.stderr, flush=True)
        finally:
            sock.close()


def serve_forked(path: str, template: int) -> None:
    """The child side of a fork: a runner of its own, which never returns."""
    try:
        die_with_parent(template)
        reseed()
        Runner(path).serve()
    except BaseException:
        traceback.print_exc()
    finally:
        os._exit(1)


def reseed() -> None:
    """Give a forked runner its own random state.

    A fork starts with a copy of its template's torch and numpy generators, so
    without this every runner would draw the same numbers. Python's ``random``
    reseeds itself in a forked child. A runner started from nothing draws its
    own.
    """
    import torch

    torch.seed()
    numpy = sys.modules.get("numpy")
    if numpy is not None:
        numpy.random.seed()


def reap(children: "set[int]") -> None:
    for pid in list(children):
        if os.waitpid(pid, os.WNOHANG)[0]:
            children.discard(pid)


def cuda_started(pid="self") -> bool:
    """Whether process ``pid`` (this one by default) has the GPU driver open."""
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            if os.readlink(f"/proc/{pid}/fd/{fd}").startswith("/dev/nvidia"):
                return True
        except OSError:  # closed since the listing
            pass
    return False


if __name__ == "__main__":
    # <socket> <parent pid> runner|template [model_key]
    path, parent, mode = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    model_key = sys.argv[4] if len(sys.argv) > 4 else None
    if mode == "template":
        build(model_key)
        serve_template(path, parent)
    else:
        die_with_parent(parent)
        build(model_key)
        Runner(path).serve()
