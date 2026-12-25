#!/usr/bin/env python3
"""Directo de padel y MotoGP: la app no puede leer esas webs desde el movil, asi que lo hace GitHub.
Mientras hay partidos o carreras lee el marcador cada minuto y lo deja en live.json, en la rama 'directo'
(un solo commit que se reemplaza: ni ensucia el historial ni publica la web). Solo usa la libreria estandar."""
import json, os, re, subprocess, sys, time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import padel
from update import get_json, iso, parse

ROOT = Path(__file__).parent
BRANCH = "directo"
STEP = 60                       # segundos entre lecturas (lo mismo que refresca la web de Premier Padel)
MAX_RUN = timedelta(hours=5, minutes=20)  # un trabajo de GitHub dura como mucho 6 h
AHEAD = timedelta(hours=6)      # GitHub retrasa el cron varias horas: se arranca antes y se espera
MOTOGP = "https://api.motogp.pulselive.com/motogp/v1/timing-gateway/livetiming-lite"
SESSION = {"Carrera": "RAC", "Carrera sprint": "SPR"}


def utcnow():
    return datetime.now(timezone.utc)


def windows(events, done):
    """(inicio, fin, deporte) de los ratos en que puede haber directo."""
    out = []
    for e in events:
        if e["s"] not in ("padel", "motogp") or e.get("res") or (e["s"], e["title"]) in done:
            continue
        if e.get("start"):
            t = parse(e["start"])
            before, after = (90, 300) if e["s"] == "padel" else (5, 240)  # en padel la hora es orientativa
            out.append((t - timedelta(minutes=before), t + timedelta(minutes=after), e["s"]))
        elif e["s"] == "padel":  # dia conocido, orden de juego aun sin publicar
            t = parse(e["date"] + "T06:00")
            out.append((t, t + timedelta(hours=17), "padel"))
    return out


def venue_days(t, now):
    """Dia de juego en la sede (dos de madrugada). Sin fecha, la API da siempre el primer dia del torneo."""
    try:
        now = now.astimezone(ZoneInfo(t["timezone"]))
    except Exception:
        pass
    return sorted({(now - timedelta(hours=4)).date().isoformat(), now.date().isoformat()})


def padel_live(post, tournaments, now):
    out, today = [], now.date()
    for t in tournaments:
        if not padel.day(t["start_date_utc"]) <= today <= padel.day(t["end_date_utc"]) + timedelta(days=1):
            continue
        for gender, d in [(g, d) for g in padel.GENDER for d in venue_days(t, now)]:
            data = post("getTournamentMatches", {"slug": t["slug"], "isFavourite": False, "gender": gender,
                                                 "matchStatus": "All", "date": d})
            for c in (data.get("data") or {}).get("courts") or []:
                for m in c.get("matches") or []:
                    if m.get("date") == d and padel.rnd(m.get("round_name")) and m.get("status") in ("P", "F"):
                        e = padel_match(m)
                        if e:
                            out.append(e)
    return out


def padel_match(m):
    teams = sorted(m.get("teams") or [], key=lambda x: x.get("team_no", 0))
    if len(teams) < 2 or not m.get("start_date_time"):
        return None
    a, b = [(t.get("score") or {}) for t in teams[:2]]
    sets = [(a.get(f"set{i}"), b.get(f"set{i}")) for i in range(1, 6)]
    sets = [(x, y) for x, y in sets if x is not None and y is not None]
    playing = m["status"] == "P"
    win = None if playing else padel.winner(m, sets)
    return {"s": "padel", "win": win, "start": iso(padel.utc_of(m["start_date_time"]).replace(tzinfo=timezone.utc)),
            "title": f"{padel.pair(teams[0])} – {padel.pair(teams[1])}", "state": "in" if playing else "post",
            "text": " ".join(f"{x}-{y}" for x, y in sets) or "–", "detail": f"Set {len(sets)}" if playing and sets else ""}


def motogp_live(feed, events, now):
    """La carrera de MotoGP que toca ahora, si es la que esta dando el servicio de tiempos."""
    h = (feed or {}).get("head") or {}
    state = {"I": "in", "S": "in", "R": "in", "D": "in", "F": "post"}.get(str(h.get("session_status_id")))
    if not state or h.get("category") != "MotoGP":
        return []
    code = re.sub(r"\d+$", "", str(h.get("session_shortname") or ""))  # tras una bandera roja RAC pasa a ser RAC2
    for e in events:
        if e["s"] != "motogp" or not e.get("start") or SESSION.get(e["title"]) != code:
            continue
        t, d = parse(e["start"]), str(h.get("datet") or "")
        if not t - timedelta(minutes=15) <= now <= t + timedelta(hours=4) or len(d) != 8 \
                or abs((date(int(d[:4]), int(d[4:6]), int(d[6:])) - t.date()).days) > 1:
            continue
        riders = sorted((r for r in (feed.get("rider") or {}).values() if (r.get("pos") or 0) > 0), key=lambda r: r["pos"])
        order = []
        for r in riders:
            first, last = (r.get("rider_name") or "").strip(), (r.get("rider_surname") or "").strip().title()
            order.append([r["pos"], f"{first} {last}".strip(), f"{first[:1]}. {last}" if first else last])
        lap = (riders[0].get("last_lap") or 0) if riders else 0
        cut = state == "post" and 0 < lap < (h.get("num_laps") or 0) - 1
        if cut and now < t + timedelta(minutes=135):  # parada a medias: puede reanudarse, aun no es el final
            state = "in"
        detail = "Interrumpida" if cut else {"R": "Bandera roja", "D": "Retrasada"}.get(h["session_status_id"], f"Vuelta {lap}" if lap else "")
        return [{"s": "motogp", "start": e["start"], "title": e["title"], "state": state, "order": order,
                 "text": "|".join(o[1] for o in order), "detail": detail if state == "in" else ""}]
    return []


def git(*args, data=None):
    env = {**os.environ, **{f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in
                            (("NAME", "github-actions"), ("EMAIL", "github-actions@users.noreply.github.com"))}}
    return subprocess.run(["git", *args], cwd=ROOT, env=env, input=data and data.encode(), capture_output=True,
                          check=True, timeout=60).stdout.decode().strip()


def publish(events):
    body = json.dumps({"updated": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "events": events}, ensure_ascii=False, indent=1)
    blob = git("hash-object", "-w", "--stdin", data=body)
    tree = git("mktree", data=f"100644 blob {blob}\tlive.json\n")
    commit = git("commit-tree", tree, "-m", "Marcadores en directo")
    git("push", "-f", "-q", "origin", f"{commit}:refs/heads/{BRANCH}")


def dispatch(workflow):
    subprocess.run(["gh", "workflow", "run", workflow, "--ref", "main"], cwd=ROOT, check=True, timeout=60)


def attempt(what, fn, default=None):
    """Un fallo suelto (red, web caida) no debe parar el directo."""
    try:
        return fn()
    except Exception as e:
        print(f"aviso: {what}: {e!r}")
        return default


def from_branch(branch, name):
    git("fetch", "-q", "--depth=1", "origin", branch)
    return json.loads(git("show", f"FETCH_HEAD:{name}"))["events"]


class Board:
    """Ultimo marcador conocido de cada partido. Que falle o acabe un deporte no borra lo del otro."""

    def __init__(self, events=()):
        self.rows = {(e["s"], e["title"]): (None, e) for e in events if e["state"] == "post"}

    def put(self, sport, found, now):
        """Anota una lectura buena; devuelve True si algo ha terminado desde la anterior."""
        new = {(e["s"], e["title"]): (now, e) for e in found}
        gone = [k for k, (_, e) in self.rows.items() if k[0] == sport and e["state"] == "in" and k not in new]
        ended = gone or [k for k, (_, e) in new.items() if e["state"] == "post" and k not in self.done()]
        for k in gone:
            del self.rows[k]
        self.rows.update(new)
        return bool(ended)

    def done(self):
        return {k for k, (_, e) in self.rows.items() if e["state"] == "post"}

    def playing(self, now):
        """Deportes con algo en juego segun la ultima lectura, aunque se pasen de su horario."""
        return {k[0] for k, (_, e) in self.rows.items() if e["state"] == "in" and now - parse(e["start"]) < timedelta(hours=8)}

    def current(self, now):
        for k, (seen, e) in list(self.rows.items()):
            if now - parse(e["start"]) > timedelta(hours=48) or (e["state"] == "in" and now - seen > timedelta(minutes=10)):
                del self.rows[k]
        return [e for _, e in self.rows.values()]


def main():
    began = utcnow()
    events = json.loads((ROOT / "events.json").read_text("utf-8"))["events"]
    board = Board(attempt("marcadores anteriores", lambda: from_branch(BRANCH, "live.json"), []))
    last = board.current(began)
    post, tournaments, pending = None, [], False
    last_pub = asked = began - MAX_RUN
    last_read = began
    while True:
        now = utcnow()
        if now - last_read > timedelta(minutes=5):
            events, last_read = attempt("leer events.json", lambda: from_branch("main", "events.json"), events), now
        w = windows(events, board.done())
        active = {s for a, b, s in w if a <= now <= b} | board.playing(now)
        nxt = min((a for a, b, s in w if a > now), default=None)
        if not active and (nxt is None or nxt - now > AHEAD):
            print("nada en juego en las proximas horas")
            break
        if now - began > MAX_RUN:
            if attempt("relevo", lambda: dispatch("live.yml") or True):
                print("relevo: sigue otro trabajo")
                break
            if now - began > MAX_RUN + timedelta(minutes=20):
                break  # GitHub corta a los 350 min; seguira el siguiente cron
        if "padel" in active:
            if post is None:
                post = attempt("credencial de padel", padel.direct)
            if post and not tournaments:
                tournaments = attempt("torneos", lambda: post("getTournaments", {"year": now.year, "type": "all"})["data"], [])
            found = attempt("padel", lambda: padel_live(post, tournaments, now)) if tournaments else None
            if found is not None:
                pending |= board.put("padel", found, now)
        if "motogp" in active:
            found = attempt("motogp", lambda: motogp_live(get_json(MOTOGP, tries=1), events, now))
            if found is not None:
                pending |= board.put("motogp", found, now)
        rows = board.current(now)
        if rows != last or (board.playing(now) and now - last_pub > timedelta(minutes=4)):
            if attempt("publicar", lambda: publish(rows) or True):
                print(f"{now:%H:%M} " + "; ".join(f"{e['title']} {e['text'][:40]} {e['detail']}" for e in rows if e["state"] == "in"))
                last, last_pub = rows, now
        if pending and now - asked > timedelta(minutes=10):  # al acabar: resultado y cruces nuevos al calendario
            if attempt("pedir actualizacion", lambda: dispatch("update.yml") or True):
                pending, asked = False, now
        sys.stdout.flush()
        time.sleep(STEP if active or pending else min(600, max(STEP, (nxt - now).total_seconds())))
    if pending:
        attempt("pedir actualizacion", lambda: dispatch("update.yml"))


if __name__ == "__main__":
    main()
