"""Resident entry point for Cindy's automation scheduler (lifecycle="resident").

The process is the controller. It owns its sampling clock and keeps ONE
connection to the 352 cloud open for its whole life; no cron is involved in
the beat. Cindy's host starts it, watches the heartbeat, and restarts it if it
dies (default: 5 restarts/hour, then a 30 min breaker).

Protocol (cindy-script/1, resident dialect) -- stdout only carries frames:
    {"type":"ready","lifecycle":"resident","heartbeatIntervalMs":N}  once
    {"type":"heartbeat","memoryBytes":N}              every N ms (N = negotiated)
    {"type":"event_result","seq":N,"ok":true,...}     answer to every event
    {"type":"call","capability":"state.set",...}      state -> Cindy's state store
    {"type":"complete",...}                           only when we choose to exit
stdin:
    {"type":"event",...}   manual "run now" (metadata.note) -- samples right away
    {"type":"stop",...}    host asks us to leave; we exit 0

The ready frame must echo the negotiated heartbeatIntervalMs and we must emit
heartbeat frames ourselves at that rate (host kills us at 60 s without them).
Log lines go to autopm.log + stderr.
"""
import json
import sys
import threading
import time

import autopm

CALL_TIMEOUT = 10
HEARTBEAT_MS = 10000   # must match the schedule's resident.heartbeatIntervalMs


def emit(frame):
    sys.stdout.write(json.dumps({"protocol": "cindy-script/1", **frame},
                                ensure_ascii=False) + "\n")
    sys.stdout.flush()


class Controller:
    """Owns the single cloud session and the sampling clock."""

    def __init__(self):
        self.cli = None
        self.cyc = None
        self.failures = 0
        self.cycles = 0
        self.last = "resident started"
        self.brief = "starting"

    def connect(self):
        if self.cli is not None:
            return
        cyc = self.cyc or autopm.Cycle(autopm.load_state())
        cached = cyc.work_server
        cli = autopm.build_client(tuple(cached) if cached else None)
        threading.Thread(target=cli.recv_loop, daemon=True).start(),
        self.cli, self.cyc = cli, cyc

    def drop(self):
        try:
            if self.cli is not None:
                self.cli.close()
        except Exception:
            pass
        self.cli = None

    def sample(self, note=""):
        """One decision cycle on the existing session. Returns a summary line."""
        with autopm.CycleLock(autopm.LOCK_PATH):
            self.connect()
            cli, cyc = self.cli, self.cyc
            now = time.time()
            cli.got_state.clear()
            cli.query_state()
            if not cli.got_state.wait(12):
                raise autopm.c352.ProtocolError("no state frame after query")
            d = cli.dev
            pm_dev = d.pm25 if d.pm25 is not None else 0
            cur = cyc.sync(d.gear, now)
            pm_bohu = autopm.bohu_pm25()
            eff = cyc.control(pm_bohu, pm_dev, cur, now, dev_on=bool(d.on))
            if cyc.action:
                cli.set_mode(autopm.MODE_MANUAL)
                cli.set_speed((autopm.G2, autopm.G4, autopm.GMAX)[cyc.action[1]])
                autopm.log.info("gear command sent -> %s",
                                autopm.LEVEL_NAME[cyc.action[1]])
            cyc.work_server = list(cli.work_server) if cli.work_server else None
            autopm.save_state(cyc.state())
            summary = ("pm25 bohu=%s purifier=%s eff=%s follow=%s | on=%s gear=%s"
                       % (pm_bohu, pm_dev, eff,
                          "yes" if cyc.remote_helpable else "no", d.on, d.gear))
            if cyc.action:
                summary += "  %s -> %s" % (autopm.LEVEL_NAME[cyc.action[0]],
                                           autopm.LEVEL_NAME[cyc.action[1]])
            if note:
                summary += " | note: " + note
            autopm.log.info(summary)
            self.cycles += 1
            self.last = summary
            self.brief = "PM2.5 检测仪%s / 净化器%s，%s档%s" % (
                pm_bohu, pm_dev, d.gear,
                "" if d.on else "（关机）")
            self.failures = 0
            return summary

    def sample_retrying(self, note=""):
        try:
            return True, self.sample(note)
        except Exception as e:
            self.failures += 1
            autopm.log.error("cycle failed (%s): %r", self.failures, e)
            self.drop()
            self.brief = "采样失败 %s 次：%s" % (self.failures, repr(e)[:80])
            return False, repr(e)


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ctl = Controller()
    autopm.log.info("resident start: own loop every %ss, no cron", autopm.INTERVAL)
    emit({"type": "ready", "lifecycle": "resident",
          "heartbeatIntervalMs": HEARTBEAT_MS})

    def beater():
        """Heartbeat frames keep the host's 60 s watchdog happy."""
        while not stopping.wait(HEARTBEAT_MS / 1000):
            try:
                emit({"type": "heartbeat"})
            except Exception:
                return

    stopping = threading.Event()
    calls = {}          # call id -> threading.Event
    results = {}

    def publish():
        """Push a short status into Cindy's state store (capability state.set)."""
        try:
            cid = str(int(time.time() * 1000))
            ev = threading.Event()
            calls[cid], results[cid] = ev, None
            emit({"type": "call", "id": cid, "capability": "state.set",
                  "args": {"key": "autopm.status", "value": ctl.brief}})
            ev.wait(CALL_TIMEOUT)
        except Exception:
            pass

    def sampler():
        """The real beat: one sample per INTERVAL, independent of any host event."""
        if stopping.wait(2):
            return
        while not stopping.is_set():
            ok, _ = ctl.sample_retrying()
            publish()
            wait = autopm.INTERVAL if ok else min(60, 5 * max(1, ctl.failures))
            if stopping.wait(wait):
                return

    threading.Thread(target=sampler, daemon=True).start()
    threading.Thread(target=beater, daemon=True).start()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            frame = json.loads(line)
        except ValueError:
            continue
        ftype = frame.get("type")

        if ftype == "call_result":          # answer to our state.set call
            cid = str(frame.get("id", ""))
            results[cid] = frame
            if cid in calls:
                calls[cid].set()
            continue

        if ftype == "stop":
            autopm.log.info("stop frame received (%s) -> shutting down",
                            frame.get("reason", ""))
            break

        if ftype != "event":
            continue

        seq = frame.get("seq", 0)
        note = (frame.get("metadata") or {}).get("note", "").strip()
        if note:
            ok, summary = ctl.sample_retrying(note)
            publish()
        else:
            # No cron exists any more; an event without a note is just a ping.
            ok, summary = True, "resident alive: %s" % ctl.last
        emit({"type": "event_result", "seq": seq, "ok": ok, "summary": summary})

    stopping.set()
    ctl.drop()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
