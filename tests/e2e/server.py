"""The real app for the browser suites, with only what can't be tested
against the live world replaced: weather comes from fixed samples (so runs
are repeatable and need no aviationweather.gov access), Hoppie's ACARS
network is a fake (TESTLOGON1: every aircraft online; TESTLOGON2: none), so
is SayIntentions (TESTSIKEY0255 / TESTSIKEY0128: aircraft taking 255 / 128 characters), so
is Navigraph's sign-in (it signs in "e2e_pilot" at once), the networks' ATIS
come from recorded samples (tests/fixtures/atis_*.json: VATSIM has Gatwick
08R, nothing at Belfast City), and a scenario can pin the random rolls a
suite depends on.

    python tests/e2e/server.py --seed                  # reset the test pilot's data
    python tests/e2e/server.py --scenario mel --port 5055

Scenarios:
  demo    weather samples only
  mel     A320 weather radar, pack and APU deferred, plus a CDL item, with
          thunderstorms forecast everywhere (a NO-GO to swap out of)
  mel738  737 boost pump (rear), centre tank pump and pack items
  ops     every first leg gets an ATFM delay (code 81, 25 min)
  simbrief  SEND TO SIMBRIEF generates the plan through a fake SimBrief API,
          with the pilot's saved airframes (on for everyone, not only admins)

Needs DATABASE_URL (a throwaway database: --seed deletes the "local"
pilot's PIREPs and settings) and no Supabase variables, so the app runs
signed in as the single local pilot.
"""
import argparse
import base64
import hashlib
import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
for var in ("SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SENTRY_DSN"):
    os.environ.pop(var, None)

import flask  # noqa: E402

import acars  # noqa: E402
import atis  # noqa: E402
import app  # noqa: E402
import db  # noqa: E402
import navigraph  # noqa: E402
import sayintentions  # noqa: E402
import simbrief_api  # noqa: E402
import techlog  # noqa: E402
import wxmap  # noqa: E402

PILOT = "local"


def _h(icao, n):
    return int(hashlib.md5(icao.encode()).hexdigest(), 16) % n


def sample_metar(icao):
    wind = f"{(_h(icao, 36) * 10) or 360:03d}{8 + _h(icao, 14):02d}KT"
    t = 12 + _h(icao, 14)
    variants = [f"9999 FEW0{30 + _h(icao, 20)} {t:02d}/{t - 7:02d} Q10{14 + _h(icao, 9)} NOSIG",
                f"9999 SCT035 BKN080 {t:02d}/{t - 5:02d} Q101{_h(icao, 9)} NOSIG",
                f"CAVOK {t + 4:02d}/{t - 6:02d} Q101{5 + _h(icao, 4)} NOSIG",
                f"6000 -RA BKN022 OVC045 {t - 3:02d}/{t - 5:02d} Q100{6 + _h(icao, 3)} TEMPO 4000 RA",
                f"2500 BR BKN007 {t - 4:02d}/{t - 5:02d} Q100{8 + _h(icao, 2)} BECMG 5000"]
    return f"{icao} 281050Z {wind} {variants[[0, 0, 0, 1, 1, 2, 2, 3, 4][_h(icao, 9)]]}"


def sample_taf(icao):
    return (f"TAF {icao} 281100Z 2812/2918 {(_h(icao, 36) * 10) or 360:03d}10KT 9999 SCT040 "
            f"TEMPO 2814/2818 BKN025 SHRA BECMG 2900/2902 VRB05KT")


def _category(raw):
    if " 2500 " in raw or "BKN007" in raw:
        return "IFR"
    if "BKN022" in raw:
        return "MVFR"
    return "VFR"


SIGMETS = [
    {"id": "A3", "hazard": "TS", "hazard_name": "Thunderstorms", "qualifier": "EMBD", "fir": "BREST FIR",
     "from": "2026-09-28T09:00Z", "to": "2026-09-28T13:00Z", "base": 0, "top": 38000, "dir": "NE", "spd": 15, "chng": "INTSF",
     "raw": "LFRR SIGMET A3 VALID 280900/281300 LFPW- LFRR BREST FIR EMBD TS OBS AT 0850Z TOP FL380 MOV NE 15KT INTSF=",
     "coords": [[47.0, -3.0], [48.5, -1.0], [47.5, 0.5], [46.0, -1.5], [47.0, -3.0]]},
    {"id": "B1", "hazard": "TURB", "hazard_name": "Turbulence", "qualifier": "SEV", "fir": "MILANO FIR",
     "from": "2026-09-28T10:00Z", "to": "2026-09-28T14:00Z", "base": 25000, "top": 38000, "dir": None, "spd": None, "chng": "NC",
     "raw": "LIMM SIGMET B1 VALID 281000/281400 LIMM- LIMM MILANO FIR SEV TURB FCST FL250/380 STNR NC=",
     "coords": [[46.0, 7.0], [47.0, 11.0], [45.5, 12.0], [45.0, 8.0]]},
]


def patch_weather():
    app.fetch_weather_batch = lambda icaos: {i: {"metar": sample_metar(i), "taf": sample_taf(i)} for i in set(icaos)}
    wxmap.metar_categories = lambda icaos, ua: {"updated": "2026-09-28T10:50Z", "stale": False, "stations": {
        i: {"cat": _category(sample_metar(i)), "raw": sample_metar(i), "obs": "2026-09-28T10:50Z"} for i in icaos}}
    wxmap.current_sigmets = lambda ua: {"updated": "2026-09-28T10:52Z", "stale": False, "sigmets": SIGMETS}


class _HoppieAnswer:
    status_code = 200

    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


def patch_hoppie():
    # TESTLOGON1: every aircraft online; TESTLOGON2: accepted, nobody online
    def post(url, data=None, timeout=None):
        logon = data.get("logon")
        if logon not in ("TESTLOGON1", "TESTLOGON2"):
            return _HoppieAnswer("error {illegal logon code}")
        if data.get("type") == "ping":
            return _HoppieAnswer("ok {" + (data.get("packet", "") if logon == "TESTLOGON1" else "") + "}")
        return _HoppieAnswer("ok")
    acars.requests.post = post


class _JsonAnswer:
    def __init__(self, body):
        self.body, self.status_code = body, 200

    def json(self):
        return self.body


class _TextAnswer:
    status_code = 200

    def __init__(self, text):
        self.text = text

    def json(self):
        raise ValueError("not JSON")


# Fake SayIntentions pilot keys, each standing for an aircraft's message limit
SAYINTENTIONS_LIMITS = {"TESTSIKEY0255": 255, "TESTSIKEY0128": 128}


def patch_sayintentions():
    """SayIntentions' sayAs, as it answers: HTTP 200 with "OK", or with an
    error naming the aircraft's limit; unknown pilot keys are refused."""
    sayintentions.DEVELOPER_KEY = "e2e-developer-key"
    others = sayintentions.requests.get

    def get(url, params=None, headers=None, timeout=None, **kwargs):
        if url != sayintentions.URL:
            return others(url, params=params, headers=headers, timeout=timeout, **kwargs)
        limit = SAYINTENTIONS_LIMITS.get(params.get("api_key"))
        if limit is None:
            return _JsonAnswer({"error": "Invalid API key"})
        if len(params["message"]) > limit:
            return _JsonAnswer({"error": f"Message too long: {len(params['message'])} characters. Maximum is {limit} characters."})
        return _TextAnswer("OK")
    sayintentions.requests.get = get


def patch_atis():
    """VATSIM, IVAO and SayIntentions answer with recorded ATIS samples."""
    def sample(name):
        with open(os.path.join(ROOT, "tests", "fixtures", f"atis_{name}.json")) as f:
            return json.load(f)
    feeds = {atis.VATSIM_URL: sample("vatsim"), atis.IVAO_URL: sample("ivao")}
    atis._feed = lambda name, url: feeds[url]
    si = sample("sayintentions")["airports"]
    atis._sayintentions_airports = lambda icaos, api_key: [a for a in si if a["airport"] in icaos]


def patch_navigraph(port):
    """Navigraph's sign-in page answers at once for the pilot "e2e_pilot";
    its token endpoint hands out tokens for any code."""
    navigraph.CLIENT_ID, navigraph.CLIENT_SECRET = "vd-e2e", "e2e-secret"
    navigraph.IDENTITY_URL = f"http://localhost:{port}/__navigraph"
    claims = base64.urlsafe_b64encode(json.dumps({"sub": "e2e-1", "preferred_username": "e2e_pilot"}).encode()).decode().rstrip("=")
    others = navigraph.requests.post   # Hoppie's fake: both patch the same requests module

    def post(url, data=None, timeout=None):
        if not url.startswith(navigraph.IDENTITY_URL):
            return others(url, data=data, timeout=timeout)
        if url.endswith("/connect/token"):
            return _JsonAnswer({"access_token": "e2e-access", "refresh_token": "e2e-refresh", "expires_in": 3600,
                                "id_token": f"e30.{claims}.sig"})
        return _JsonAnswer({})
    navigraph.requests.post = post

    def authorize():
        q = flask.request.args
        return flask.redirect(f"{q['redirect_uri']}?{urlencode({'code': 'e2e-code', 'state': q['state']})}")
    app.app.add_url_rule("/__navigraph/connect/authorize", "fake_navigraph_authorize", authorize)


# The pilot's saved airframes on the fake SimBrief: one per easyJet type,
# labelled the way pilots label them, and one of another airline
SIMBRIEF_AIRFRAMES = [{"airframe_internal_id": f"900_{n}", "airframe_icao": t, "airframe_name": f"E2E {t}",
                       "airframe_registration": f"G-EZ{n:02d}", "airframe_comments": f"EZY - {t}"}
                      for n, t in enumerate(["A319", "A320", "A20N", "A21N"], start=1)] + [
    {"airframe_internal_id": "900_9", "airframe_icao": "A320", "airframe_name": "E2E A320", "airframe_registration": "EI-ITA",
     "airframe_comments": "ITA - A320"}]
SIMBRIEF_SAMPLE = os.path.join(ROOT, "tests", "fixtures", "simbrief_api_latest.json")


def scenario_simbrief():
    """SimBrief's API as it answers plan generation: the OFP for the route,
    airframe and static_id asked for. /__simbrief/last shows what the app
    sent; POST /__simbrief/refuse makes the next generation fail."""
    seen = {"last": None, "refuse": False}
    simbrief_api.user_airframes = lambda token: SIMBRIEF_AIRFRAMES
    # Belfast City's alternates: Belfast International in fog all day,
    # Glasgow clear (TAFs valid from today 00Z to tomorrow 24Z)
    today, tomorrow = datetime.now(timezone.utc), datetime.now(timezone.utc) + timedelta(days=1)
    valid = f"{today:%d}00/{tomorrow:%d}24"
    alternate_tafs = {"EGAA": f"TAF EGAA {today:%d}0000Z {valid} 24008KT 9999 SCT030 TEMPO {valid} 0400 FG VV002",
                      "EGPF": f"TAF EGPF {today:%d}0000Z {valid} 24010KT 9999 FEW030"}
    weather = app.fetch_weather_batch
    app.fetch_weather_batch = lambda icaos: {
        i: ({**wx, "taf": alternate_tafs[i]} if i in alternate_tafs else wx) for i, wx in weather(icaos).items()}

    def generate(token, params):
        seen["last"] = dict(params)
        if seen["refuse"]:                       # the plan and the app's retries without optional settings
            seen["refuse"] -= 1
            raise simbrief_api.SimBriefError("OFP NOT GENERATED BY SIMBRIEF (INVALID AIRCRAFT TYPE)", status=400)
        ofp = json.load(open(SIMBRIEF_SAMPLE))
        frame = next((a for a in SIMBRIEF_AIRFRAMES if a["airframe_internal_id"] == params["type"]), None)
        ofp["origin"]["icao_code"], ofp["destination"]["icao_code"] = params["orig"], params["dest"]
        ofp["params"]["static_id"] = params.get("static_id", "")
        ofp["aircraft"]["icao_code"] = frame["airframe_icao"] if frame else params["type"]
        ofp["aircraft"]["reg"] = frame["airframe_registration"] if frame else "N320SB"
        return ofp
    simbrief_api.generate = generate
    app.app.add_url_rule("/__simbrief/last", "fake_simbrief_last", lambda: flask.jsonify(seen["last"]))

    def refuse():
        seen["refuse"] = 1 + len(app.SIMBRIEF_OPTIONAL_PARAMS)
        return flask.jsonify({"ok": True})
    app.app.add_url_rule("/__simbrief/refuse", "fake_simbrief_refuse", refuse, methods=["POST"])

    def airline_layouts():
        simbrief_api._layouts["codes"] = {"LIDO", "EZY"}
        return flask.jsonify({"ok": True})
    app.app.add_url_rule("/__simbrief/layouts", "fake_simbrief_layouts", airline_layouts, methods=["POST"])


def scenario_mel():
    base = app.fetch_weather_batch
    app.fetch_weather_batch = lambda icaos: {
        i: {"metar": v["metar"], "taf": v["taf"].replace("SHRA", "TSRA BKN030CB")} for i, v in base(icaos).items()}

    def forced(mels, cdls, mel_settings=None, cdl_settings=None, exclude_ids=(), rng=random):
        by = {m["system"]: m for m in mels}
        want = [by["Weather radar"], by["Air conditioning pack"], by["APU"]]
        return {"mels": [techlog._resolve(m, rng) for m in want if m["id"] not in exclude_ids],
                "cdl": [techlog._resolve(cdls[1], rng)]}
    techlog.roll_tech_status = forced


def scenario_mel738():
    def forced(mels, cdls, mel_settings=None, cdl_settings=None, exclude_ids=(), rng=random):
        by = {m["id"]: m for m in mels}
        return {"mels": [techlog._resolve(by[i], rng) for i in ("mel-12", "mel-40", "mel-26") if i in by], "cdl": []}
    techlog.roll_tech_status = forced


def scenario_ops():
    def forced_delay(codes, settings=None, dep_metar=None, arr_metar=None, exclude_codes=(), month=None):
        delay = dict(next(c for c in codes if c["iata_code"] == "81"))
        delay["minutes"] = 25
        return delay
    app.roll_delay = forced_delay


SCENARIOS = {"demo": lambda: None, "mel": scenario_mel, "mel738": scenario_mel738, "ops": scenario_ops,
             "simbrief": scenario_simbrief}


def seed():
    """A fresh test pilot: profile, default generation settings, a short
    logbook over the last months, and no flight in progress."""
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            for table, column in (("pireps", "user_id"), ("app_settings", "id"), ("active_flights", "user_id")):
                cur.execute(f"DELETE FROM {table} WHERE {column} = %s", (PILOT,))
    profile = dict(db.DEFAULT_SETTINGS["profile"], username="skyline_ops", first_name="Alex", last_name="Morgan",
                   nationality="United Kingdom", preferred_base="EGKK", simulator="MSFS 2024",
                   onboarding_complete=True, aircraft_owned=["738", "320"])
    db.save_settings({"profile": profile, "generation": db.DEFAULT_SETTINGS["generation"]}, PILOT)
    trips = [("EGKK", "LEPA", 125, 0), ("LEPA", "EGKK", 130, 0), ("EGKK", "LPPT", 150, 1), ("EGKK", "LIRF", 140, 1),
             ("EGKK", "EIDW", 70, 1), ("EGKK", "LGIR", 230, 2), ("EGKK", "LEMG", 150, 2), ("EGKK", "EDDB", 100, 2),
             ("EGKK", "LFMN", 110, 3), ("EGKK", "LSGG", 90, 3), ("EGKK", "GCLP", 250, 3), ("EGKK", "LHBP", 135, 4)]
    now = datetime.now(timezone.utc)
    for i, (dep, arr, eet, months_ago) in enumerate(trips):
        when = now - timedelta(days=30 * months_ago + 3 + i)
        rec = db.create_pirep({"flight_number": f"U2{8000 + i}", "callsign": f"EZY{80 + i}A",
                               "departure_icao": dep, "arrival_icao": arr,
                               "leg": {"eet_minutes": eet, "flight_number": f"U2{8000 + i}"},
                               "pirep": {"submitted_at": when.isoformat().replace("+00:00", "Z")}}, PILOT)
        with db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE pireps SET flight_date = %s WHERE id = %s", (when.date(), rec["id"]))


def clear_active_flight():
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM active_flights WHERE user_id = %s", (PILOT,))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), default="demo")
    parser.add_argument("--port", type=int, default=5055)
    parser.add_argument("--seed", action="store_true", help="reset the test pilot's data and exit")
    args = parser.parse_args()
    if not db.db_available():
        sys.exit("DATABASE_URL is not set: point it at a throwaway Postgres database")
    db.init_db()
    if args.seed:
        seed()
        print("seeded")
        return
    clear_active_flight()
    patch_weather()
    patch_hoppie()
    patch_navigraph(args.port)
    patch_sayintentions()
    patch_atis()
    # SimBrief's OFP layouts as if read from its list: LIDO only, until
    # POST /__simbrief/layouts adds easyJet's
    simbrief_api._layouts.update({"at": float("inf"), "codes": {"LIDO"}})
    SCENARIOS[args.scenario]()
    app.app.run(port=args.port, debug=False)


if __name__ == "__main__":
    main()
