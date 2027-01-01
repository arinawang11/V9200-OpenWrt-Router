# -*- coding: utf-8 -*-
"""ushell 客户端最小实现（设备端 python2.7）。

用法:
  python2 ushell_client.py <target-pid> <cmd1> [cmd2 ...]

行为:
  1) 先以只读非阻塞方式打开目标的 /ordinaryuserhome/ushell_fifo<PID>
     （必须在目标 fopen(fifo,"w") 之前存在读者，否则目标会阻塞）
  2) 逐条把命令 mq_send 到 /ushell_msq<PID>
  3) 读取 FIFO 收集输出
  4) finally 中发送 not_print_fifo 并关闭 FD

安全要点:
  - 全程 try/finally，异常/信号均尝试发 not_print_fifo 恢复目标 stdout
  - 进程必须在整个过程中存活，否则目标 stdout 指向无人读取的 FIFO
"""
import ctypes
import errno
import os
import signal
import sys
import time

O_RDONLY = 0
O_WRONLY = 1
O_NONBLOCK = 0o4000

libc = ctypes.CDLL("librt.so.1", use_errno=True)
mq_open = libc.mq_open
mq_open.restype = ctypes.c_int
mq_open.argtypes = [ctypes.c_char_p, ctypes.c_int]
mq_send = libc.mq_send
mq_send.restype = ctypes.c_int
mq_send.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint]
mq_close = libc.mq_close
mq_close.restype = ctypes.c_int
mq_close.argtypes = [ctypes.c_int]

MQ_NAME = None
_restored = [False]


def send(cmd):
    mqd = mq_open(MQ_NAME, O_WRONLY)
    if mqd < 0:
        e = ctypes.get_errno()
        print("mq_open(%s) failed: %s" % (MQ_NAME, errno.errorcode.get(e, e)))
        return False
    payload = cmd + "\x00"
    rc = mq_send(mqd, payload, len(payload), 0)
    e = ctypes.get_errno()
    mq_close(mqd)
    if rc != 0:
        print("mq_send(%r) failed: %s" % (cmd, errno.errorcode.get(e, e)))
        return False
    print(">> %s" % cmd)
    return True


QUIET = float(os.environ.get("USHELL_QUIET", "0.6"))


def drain(fd, secs, quiet=None):
    quiet = QUIET if quiet is None else quiet
    """读取 FIFO 直到静默 quiet 秒或总时长 secs。"""
    start = time.time()
    last = start
    out = []
    while True:
        now = time.time()
        if now - start > secs or now - last > quiet:
            break
        try:
            data = os.read(fd, 4096)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                time.sleep(0.05)
                continue
            out.append("[read error %s]" % errno.errorcode.get(e.errno, e.errno))
            break
        if data:
            out.append(data)
            last = time.time()
        else:
            time.sleep(0.05)
    return "".join(out)


def restore():
    if _restored[0]:
        return
    _restored[0] = True
    try:
        send("not_print_fifo")
    except Exception:
        pass


def on_signal(signum, frame):
    restore()
    os._exit(3)


def main():
    global MQ_NAME
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    pid = sys.argv[1]
    cmds = sys.argv[2:]
    MQ_NAME = "/ushell_msq%s" % pid
    fifo = "/ordinaryuserhome/ushell_fifo%s" % pid

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGHUP, on_signal)

    try:
        fd = os.open(fifo, O_RDONLY | O_NONBLOCK)
    except OSError as e:
        print("open fifo %s failed: %s" % (fifo, errno.errorcode.get(e.errno, e.errno)))
        return 1
    print("fifo opened fd=%d (%s)" % (fd, fifo))

    try:
        # 进入输出接管模式，目标的 printf 会流向本 FIFO
        send("print_fifo")
        out = drain(fd, 2.0)
        if out:
            print("--- [print_fifo] ---")
            print(out)

        for c in cmds:
            send(c)
            out = drain(fd, 3.0)
            print("--- [%s] ---" % c)
            print(out if out else "(no output)")

        restore()
        out = drain(fd, 1.5)
        if out:
            print("--- [not_print_fifo] ---")
            print(out)
    finally:
        restore()
        os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
