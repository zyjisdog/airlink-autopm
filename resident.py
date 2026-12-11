"""Resident entry point for Cindy's automation scheduler (lifecycle="resident").

Keeps ONE connection to the 352 cloud open, samples both sensors every
INTERVAL seconds, and speaks the resident variant of cindy-script/1:

    stdout -> {"protocol":"cindy-script/1","type":"ready",
               "lifecycle":"resident","heartbeatIntervalMs":10000}
             {"protocol":"cindy-script/1","type":"heartbeat","memoryBytes":N}
             {"protocol":"cindy-script/1","type":"event_result","seq":N,"ok":true,"summary":"..."}
    stdin  <- {"type":"event",...} / {"type":"stop","reason":...}

stderr carries the normal autopm log. The host restarts us on crash, on
missed heartbeats, or if RSS exceeds memoryLimitMb.
"""
import json
import sys
import threading

import autopm


def emit(frame):
    sys.stdout.write(json.dumps({"protocol": "cindy-script/1", **frame},
                                ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    autopm.log.info("resident start: hold one connection, sample every %ss", autopm.INTERVAL)
    emit({"type": "ready", "lifecycle": "resident",
          "heartbeatIntervalMs": 10000})

    state = {"seq": 0, "gear_cmds": 0, "failures": 0, "cycles": 0,
             "last": "resident started"}
    stop = threading.Event()

    def heartbeat():
        # one beat per sample interval keeps the host's watchdog quiet
        import os
        while not stop.wait(autopm.INTERVAL):
            try:
                rss = 0
                try:
                    import resource  # not on Windows
                except ImportError:
                    rss = 0
                emit({"type": "heartbeat", "memoryBytes": rss})
            except Exception:
                pass  # host restarts us if beats stop arriving

    threading.Thread(target=heartbeat, daemon=True).start()

    cli = None
    cyc = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            frame = json.loads(line)
        except ValueError:
            continue
        ftype = frame.get("type")

        if ftype == "stop":
            reason = frame.get("reason", "")
            autopm.log.info("stop frame received (%s) -> shutting down", reason)
            break

        if ftype != "event":
            continue

        seq = frame.get("seq", 0)
        note = (frame.get("metadata") or {}).get("note", "")
        ok, summary = True, ""
        try:
            now = autopm.time.time()
            with autopm.CycleLock(autopm.LOCK_PATH):
                if cli is None or cyc is None:
                    cyc = autopm.Cycle(autopm.load_state())
                    cached = cyc.work_server
                    cli = autopm.build_client(tuple(cached) if cached else None)
                    threading.Thread(target=cli.recv_loop, daemon=True).start()
                cli.got_state.clear()
                cli.query_state()
                if not cli.got_state.wait(12):
                    raise c352_err()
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
                if note:
                    summary += " | note: " + note
                if cyc.action:
                    summary += "  %s -> %s" % (autopm.LEVEL_NAME[cyc.action[0]],
                                               autopm.LEVEL_NAME[cyc.action[1]])
                autopm.log.info(summary)
                state["cycles"] += 1
                state["last"] = summary
                state["failures"] = 0
        except Exception as e:
            ok = False
            summary = repr(e)
            state["failures"] += 1
            autopm.log.error("cycle failed (%s): %r", state["failures"], e)
            try:
                if cli is not None:
                    cli.close()
            except Exception:
                pass
            cli = None
            cyc = None

        emit({"type": "event_result", "seq": seq, "ok": ok, "summary": summary})


def c352_err():
    import c352
    return c352.ProtocolError("no state frame after query")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
