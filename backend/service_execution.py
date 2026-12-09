"""Stop subprocesses with their parent order. A reopened service cannot revive them."""
import subprocess
import threading
from . import payment_trace
from .service_controls import check_order


def popen(*args, **kwargs):
    identity=payment_trace.diagnostic_identity()
    if identity: check_order(identity[0])
    process=subprocess.Popen(*args, **kwargs)
    if identity:
        def watch():
            while process.poll() is None:
                try:
                    process.wait(timeout=1)
                    return
                except subprocess.TimeoutExpired: pass
                try: check_order(identity[0])
                except Exception:
                    if process.poll() is None:
                        process.terminate()
                        try: process.wait(timeout=2)
                        except subprocess.TimeoutExpired: process.kill()
                    return
        threading.Thread(target=watch,daemon=True,name='service-order-stop').start()
    return process


def run(args, *, input=None, timeout=None, **kwargs):
    if input is not None: kwargs['stdin']=subprocess.PIPE
    process=popen(args,**kwargs)
    try:
        stdout,stderr=process.communicate(input,timeout=timeout)
        return subprocess.CompletedProcess(args,process.returncode,stdout,stderr)
    except BaseException:
        if process.poll() is None: process.kill()
        process.communicate()
        raise
