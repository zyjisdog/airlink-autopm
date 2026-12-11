"""PM2.5 linkage: Bohu monitor -> 352 X83 purifier.

One invocation = one control cycle. Everything that must survive between
cycles (gear clock, two-room isolation observation) is persisted in
state.json next to this file, so the process can exit after each run.

  python autopm.py --once --cindy    # run by Cindy's automation scheduler
  python autopm.py --loop            # legacy: stay resident in the foreground

Rules (dual sensor):
  eff = max(bohu, purifier) while the two rooms look connected
  eff > 150          -> gear 6 (max)
  eff >= 100         -> gear 4
  eff < 125 (from 6) -> gear 4
  eff < 80  (from 4) -> gear 2
  downshift only after the current gear has run MIN_HOLD seconds
  purifier room clean + monitor keeps reporting high -> rooms are not
  connected, stop following the monitor (resumes when the monitor drops)
"""
import argparse
import ctypes
import datetime
import json
import logging
import os
import platform
import sys
import threading
import time

import requests

import c352

# autopm.py's module-level logging writes to autopm.log + stderr; resident.py reuses it

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
STATE_PATH = os.path.join(BASE, "state.json")
LOG_PATH = os.path.join(BASE, "autopm.log")
LOCK_PATH = os.path.join(BASE, ".autopm.lock")

CFG = c352.load_config(CONFIG_PATH)

BOHU_URL = "http://www.bohu-tech.com/iot/api/latest"
T = CFG.get("thresholds", {})
UP4 = T.get("up_4", 100)        # >=100 -> gear 4
UPMAX = T.get("up_max", 150)    # >150  -> gear 6 (max)
DOWN4 = T.get("down_4", 125)    # <125  -> gear 4 (from 6)
DOWN2 = T.get("down_2", 80)     # <80   -> gear 2 (from 4)
INTERVAL = CFG.get("interval_s", 60)
# hold mode: stay connected for this long, then exit cleanly so the next run takes over
HOLD_SECONDS = int(CFG.get("hold_s", 23 * 3600))
G2, G4, GMAX = 1, 3, 5          # 0-based indices into GEARS -> values 2/4/6
MIN_HOLD = CFG.get("min_hold_s", 900)   # gear must run this long before downshift
NEAR_ZERO = CFG.get("near_zero", 20)    # purifier room this clean -> nothing left to filter
FAST_GIVE_UP = CFG.get("fast_give_up_s", 300)   # ... so isolation shows up in 5 min
GIVE_UP = CFG.get("give_up_s", 1800)    # otherwise observe 30 min before giving up
MODE_MANUAL = 2                 # MODES[] index
GEAR_LEVEL = {2: 0, 4: 1, 6: 2}
LEVEL_NAME = ("gear2", "gear4", "gear6")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8"),
              logging.StreamHandler(sys.stderr)])
log = logging.getLogger("autopm")


def bohu_pm25():
    # trust_env=False: Windows system proxy (e.g. a local 10808 client) must not hijack this call
    s = requests.Session()
    s.trust_env = False
    try:
        r = s.get(BOHU_URL, params={"device_id": CFG["bohu_device_id"]},
                  headers={"Cookie": f"uid={CFG['bohu_uid']}"}, timeout=15)
        r.raise_for_status()
        j = r.json()
    finally:
        s.close()
    pm = j["pm25"]
    ts = j.get("ts", "")
    # staleness guard: if Bohu data is older than 10 min, do not act on it
    if ts:
        try:
            t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
            age = (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds()
            if age > 600:
                raise ValueError(f"stale Bohu data {ts} (age {age:.0f}s)")
        except ValueError:
            raise
        except Exception:
            pass
    return pm


def refresh_tokens():
    """Rotate access/refresh/air token. Non-fatal: refresh_token is single-use,
    so a consumed/expired one must not block control (a live air_token still works)."""
    try:
        api = c352.Api(CFG.get("access_token"))
        r = api._call("POST", "/api/v1/enduser/refresh_token",
                      {"refresh_token": CFG["refresh_token"]})
        data = r.get("data") or {}
        if not data.get("air_token"):
            log.warning("token refresh returned no air_token: %s", r)
            return False
        CFG["token"] = data["air_token"]
        CFG["access_token"] = data.get("access_token", CFG["access_token"])
        CFG["refresh_token"] = data.get("refresh_token", CFG["refresh_token"])
        CFG["expires_at"] = data.get("expires_at", CFG.get("expires_at", ""))
        json.dump(CFG, open(CONFIG_PATH, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)
        log.info("tokens refreshed, expires_at=%s", CFG["expires_at"])
        return True
    except Exception as e:
        log.warning("token refresh failed (%r), using stored air_token", e)
        return False


def build_client(work_server=None):
    dev = c352.Device(
        mac=int(CFG["purifier_mac"].replace("-", "").replace(":", ""), 16),
        auth_code=int(CFG["auth_code"], 16),
        company_code=int(CFG["company_code"], 16),
        device_type=int(CFG["device_type"], 16))
    for attempt in (0, 1):
        cli = c352.Tcp352(CFG["token"], dev, work_server=work_server)
        try:
            cli.connect()
            return cli
        except c352.ProtocolError as e:
            if "join refused" not in str(e) or attempt:
                raise
            log.warning("join refused, refreshing token and retrying")
            if not refresh_tokens():
                raise
            work_server = None   # let the balance server pick a fresh one
            dev.idx = 0
    raise c352.ProtocolError("could not join after token refresh")


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


def _pid_alive(pid):
    """Is this pid still running? Used so a crashed run cannot leave a lock behind."""
    if not pid:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if platform.system() == "Windows":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class LockBusy(RuntimeError):
    """Another controller is alive and heartbeating; this run should skip quietly."""


class CycleLock:
    """Only one process may talk to the purifier at a time.

    The lock records its pid: if that process died (crash, kill, reboot) the lock is
    taken over immediately instead of blocking the next scheduled run.
    """

    def __init__(self, path, stale=240):
        self.path, self.stale, self.fd = path, stale, None

    def __enter__(self):
        for _ in range(3):
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode())
                return self
            except FileExistsError:
                try:
                    holder = int(open(self.path).read().strip() or 0)
                except (OSError, ValueError):
                    holder = 0
                if holder and not _pid_alive(holder):
                    log.warning("lock held by dead pid %s -> taking over", holder)
                    self._steal()
                    continue
                try:
                    age = time.time() - os.path.getmtime(self.path)
                except OSError:
                    continue
                if age < self.stale:
                    raise LockBusy(f"controller already running (pid {holder}, alive, {age:.0f}s)")
                log.warning("lock held by live pid %s but silent %ds -> taking over", holder, age)
                self._steal()
        raise RuntimeError("could not acquire cycle lock")

    def _steal(self):
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def touch(self):
        try:
            os.utime(self.path, None)
        except OSError:
            pass

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
        try:
            os.unlink(self.path)
        except OSError:
            pass


class Cycle:
    """Decision state that must outlive a single run."""

    def __init__(self, state):
        self.level = state.get("level")
        self.level_since = state.get("level_since") or 0.0
        self.remote_helpable = state.get("remote_helpable", True)
        self.isolated_since = state.get("isolated_since")
        ws = state.get("work_server")
        self.work_server = tuple(ws) if ws else None
        self.just_gave_up = False
        self.action = None      # (from_level, to_level) when a gear change was sent

    def state(self):
        return {"level": self.level, "level_since": self.level_since,
                "remote_helpable": self.remote_helpable,
                "isolated_since": self.isolated_since,
                "work_server": self.work_server,
                "updated": datetime.datetime.now().isoformat(timespec="seconds")}

    def sync(self, gear, now):
        """Adopt the gear the device is actually in (it may have been moved by hand)."""
        cur = GEAR_LEVEL.get(gear)
        if cur is None:
            # a gear we never set (1/3/5): treat it as fresh so we respect MIN_HOLD
            cur = 0 if gear <= 3 else 1
            if self.level != cur:
                log.info("device is in gear %s (not managed) -> treating as %s",
                         gear, LEVEL_NAME[cur])
                self.level = cur
                self.level_since = now
            return cur
        if self.level != cur:
            log.info("device gear %s != remembered level %s -> resync",
                     gear, (LEVEL_NAME[self.level] if self.level is not None else None))
            self.level = cur
            self.level_since = now
        return cur

    def control(self, pm_bohu, pm_dev, cur, now, dev_on=True):
        # 关机时它自己的读数是 0（不是「房间干净」）：此时没有任何本屋信息，
        # 不能据此判定两屋隔离，也不能用 0 去压低 eff，只能按检测仪行事
        if not dev_on:
            self.isolated_since = None
            self.remote_helpable = True
            eff = pm_bohu
            target = cur
            if eff > UPMAX:
                target = 2
            elif eff >= UP4:
                target = max(target, 1)
            if target == cur:
                if cur == 2 and eff < DOWN4:
                    target = 1
                elif cur == 1 and eff < DOWN2:
                    target = 0
            self.just_gave_up = False
            return eff

        # 远程需求判定：净化器只净化自己所在房间。若本屋已干净、检测仪却持续报高，
        # 说明两屋不通风，拉高档位毫无作用 -> 停止追随，直到检测仪回落（通风了）再恢复
        if pm_bohu < DOWN2:
            self.remote_helpable = True
            self.isolated_since = None
        elif pm_dev < DOWN2 and pm_bohu >= UP4:
            # 本屋读数已是个位数时，再等 30 分钟毫无意义：高档位在本屋已无事可做
            limit = FAST_GIVE_UP if pm_dev < NEAR_ZERO else GIVE_UP
            if self.isolated_since is None:
                self.isolated_since = now
            elif self.remote_helpable and now - self.isolated_since > limit:
                self.remote_helpable = False
                self.just_gave_up = True    # 允许本周期直接落到本屋读数对应的档位
                log.warning("检测仪 %.0f 高而净化器所在房间已成 %.0f、持续 %d 分钟："
                            "判定两屋不通风，暂停追随检测仪（本屋仍按自身读数调节）",
                            pm_bohu, pm_dev, limit // 60)
        else:
            self.isolated_since = None

        # 双传感器：跟随中取两者较大值（任一偏高就升档），放弃后只认本屋读数
        eff = max(pm_dev, pm_bohu if self.remote_helpable else 0)
        target = cur
        # upgrades (check max first so a spike jumps straight to gear 6)
        if eff > UPMAX:
            target = 2
        elif eff >= UP4:     # >=100 triggers gear 4 (user-confirmed boundary)
            target = max(target, 1)
        # downgrades only when not upgrading this cycle
        if target == cur:
            if cur == 2 and eff < DOWN4:
                target = 1
            elif cur == 1 and eff < DOWN2:
                target = 0
            # min hold: no downshift until current gear has run MIN_HOLD seconds.
            # 刚判定两屋隔离的那一周期例外：此时档位本来就该由本屋读数决定
            if target < cur and not self.just_gave_up and now - self.level_since < MIN_HOLD:
                target = cur

        if target != cur:
            names = LEVEL_NAME
            src = "bohu" if pm_bohu >= pm_dev else "purifier"
            log.info("pm25 bohu=%s purifier=%s follow=%s (driven by %s): %s -> %s",
                     pm_bohu, pm_dev, "yes" if self.remote_helpable else "no",
                     src, names[cur], names[target])
            self.action = (cur, target)
            self.level = target
            self.level_since = now
        self.just_gave_up = False
        return eff


def sample_cycle(cli, cyc, now):
    """One decision cycle on an already-connected client. Returns a one-line summary."""
    cli.got_state.clear()
    cli.query_state()
    if not cli.got_state.wait(12):
        raise c352.ProtocolError("no state frame after query (device offline?)")
    d = cli.dev
    pm_dev = d.pm25 if d.pm25 is not None else 0
    cyc.action = None                       # this cycle starts with no pending change
    cur = cyc.sync(d.gear, now)
    pm_bohu = bohu_pm25()
    eff = cyc.control(pm_bohu, pm_dev, cur, now, dev_on=bool(d.on))

    outcome = ""
    if cyc.action:
        cli.set_mode(MODE_MANUAL)   # manual so the gear sticks; never powers on/off
        cli.set_speed((G2, G4, GMAX)[cyc.action[1]])
        log.info("gear command sent -> %s", LEVEL_NAME[cyc.action[1]])
        want = (2, 4, 6)[cyc.action[1]]
        # read back: a gear frame can lag behind, or the device may refuse
        time.sleep(1.2)
        cli.got_state.clear()
        cli.query_state()
        if cli.got_state.wait(6):
            got = cli.dev.gear
            if got == want:
                outcome = " (confirmed)"
            else:
                outcome = " (NOT applied, device still in gear %s)" % got
                log.warning("device did not take %s: still in gear %s",
                            LEVEL_NAME[cyc.action[1]], got)
                cyc.level = GEAR_LEVEL.get(got, cyc.level)
                cyc.level_since = time.time()
        else:
            outcome = " (no read-back frame)"
            log.warning("no state frame after gear command; cannot confirm")
    cyc.work_server = list(cli.work_server) if cli.work_server else None
    save_state(cyc.state())

    summary = ("pm25 bohu=%s purifier=%s eff=%s follow=%s | purifier on=%s gear=%s%s"
               % (pm_bohu, pm_dev, eff, "yes" if cyc.remote_helpable else "no",
                  d.on, d.gear, "" if d.on else " (off: gear commands idle)"))
    if outcome:
        summary = "%s%s" % (summary, outcome)
    log.info(summary)
    return summary


def run_once():
    """One control cycle. Returns a one-line summary for the automation history."""
    now = time.time()
    with CycleLock(LOCK_PATH):
        cyc = Cycle(load_state())
        cached = cyc.work_server
        cli = build_client(tuple(cached) if cached else None)
        try:
            threading.Thread(target=cli.recv_loop, daemon=True).start()
            return sample_cycle(cli, cyc, now)
        finally:
            try:
                cli.close()
            except Exception:
                pass


def emit_complete(text):
    """cindy-script/1: the host reads stdout as JSONL and requires a complete frame."""
    sys.stdout.write(json.dumps({"protocol": "cindy-script/1", "type": "complete",
                                 "resultText": text}, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def run_loop():
    log.info("autopm loop: >=%s->g4 >%s->g6 <%s->g4 <%s->g2, hold=%ss, interval=%ss",
             UP4, UPMAX, DOWN4, DOWN2, MIN_HOLD, INTERVAL)
    while True:
        try:
            log.info(run_once())
        except Exception as e:
            log.error("cycle failed: %r", e)
        time.sleep(INTERVAL)


RETRY_LIMIT = 12   # consecutive failed cycles before we hand back to the scheduler
LOCK_STALE = 900  # a healthy holder touches the lock every 60s; 15 min of silence = hung


def run_hold():
    """Long run: hold ONE connection, one cycle per INTERVAL, until HOLD_SECONDS.

    Rationale: a JOIN is a credential use. Re-joining every few minutes invites the
    vendor's limits and token churn, so hold the session and let the scheduler be the
    watchdog: if this process dies, the next cron tick starts a fresh one within a minute.
    Returns (exit_code, last_summary, seconds_served).
    """
    started = time.time()
    deadline = started + HOLD_SECONDS
    log.info("autopm hold: >=%s->g4 >%s->g6 <%s->g4 <%s->g2, min_hold=%ss, sample=%ss, ttl=%ss",
             UP4, UPMAX, DOWN4, DOWN2, MIN_HOLD, INTERVAL, HOLD_SECONDS)
    last = "started"
    with CycleLock(LOCK_PATH, stale=LOCK_STALE) as lock:
        cyc = Cycle(load_state())
        cli = None
        failures = 0
        while time.time() < deadline:
            t0 = time.time()
            try:
                if cli is None:
                    cached = cyc.work_server
                    cli = build_client(tuple(cached) if cached else None)
                    threading.Thread(target=cli.recv_loop, daemon=True).start()
                last = sample_cycle(cli, cyc, time.time())
                failures = 0
            except Exception as e:
                log.error("cycle failed (%s/%s): %r", failures + 1, RETRY_LIMIT, e)
                try:
                    if cli is not None:
                        cli.close()
                except Exception:
                    pass
                cli = None
                failures += 1
                if failures >= RETRY_LIMIT:
                    log.error("giving up this hold after %s failures; scheduler will restart us",
                              failures)
                    return 1, last, time.time() - started
                lock.touch()
                time.sleep(min(60, 5 * failures))
                continue
            lock.touch()
            time.sleep(max(0.0, INTERVAL - (time.time() - t0)))
        if cli is not None:
            try:
                cli.close()
            except Exception:
                pass
    return 0, last, time.time() - started


def main():
    ap = argparse.ArgumentParser(description="Bohu PM2.5 -> 352 purifier linkage")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="run a single cycle (default)")
    mode.add_argument("--loop", action="store_true", help="stay resident, one cycle per interval")
    mode.add_argument("--hold", action="store_true",
                      help="long run: hold one connection for hold_s, then exit (scheduler is the watchdog)")
    ap.add_argument("--cindy", action="store_true",
                    help="talk the cindy-script/1 protocol (stdout = frames, logs = stderr)")
    a = ap.parse_args()

    if a.loop:
        run_loop()
        return
    if a.hold:
        try:
            code, last, served = run_hold()
        except LockBusy as e:
            log.info("skip: %s", e)
            if a.cindy:
                emit_complete("skipped: %s" % e)
            sys.exit(0)
        if code == 0 and a.cindy:
            emit_complete("held %s min on one connection, last: %s"
                          % (int(served // 60), last))
        sys.exit(code)
    try:
        summary = run_once()
    except LockBusy as e:
        summary = "skipped: %s" % e
        log.info(summary)
    except Exception as e:
        log.exception("cycle failed")
        # exit non-zero (and no complete frame) so the host records this run as failed
        sys.exit(1)
    if a.cindy:
        emit_complete(summary)
    else:
        print(summary)


if __name__ == "__main__":
    main()
