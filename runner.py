"""Scheduled job runner. Usage: python runner.py routine|window

Config comes from environment variables (BASE_URL, ACCT_USER, ACCT_PASS, ACCT_ZONE).
Public output is limited to step names and counters; details go to detail.log.
"""
import csv, os, re, sys, time, urllib.parse, urllib.request, itertools

BASE = os.environ["BASE_URL"].rstrip("/")
USER, PASS, ZONE = os.environ["ACCT_USER"], os.environ["ACCT_PASS"], os.environ.get("ACCT_ZONE", "1")
RATIO = float(os.environ.get("SAFE_RATIO", "1.3"))   # only fight players when all our stats >= RATIO x theirs
HERE = os.path.dirname(os.path.abspath(__file__))
DETAIL = open(os.path.join(HERE, "detail.log"), "a", encoding="utf-8")
STATS = {}
PACE = 0.5
TRIES = int(os.environ.get("TRIES") or 300)     # how often to retry a fight we narrowly lose
SKIP = {x.strip() for x in os.environ.get("SKIP", "").split(",") if x.strip()}


class Stop(Exception):
    pass


def note(*a):
    DETAIL.write(time.strftime("%Y-%m-%d %H:%M:%S ", time.gmtime(time.time() + 7 * 3600)) + " ".join(str(x) for x in a) + "\n")
    DETAIL.flush()


def bump(step, ok=True):
    s = STATS.setdefault(step, [0, 0]); s[0 if ok else 1] += 1


def g(x, k, d=""):
    m = re.search(rf"<{k}>([^<]*)", x or "")
    return m.group(1) if m else d


def gi(x, k, d=0):
    try: return int(g(x, k, d))
    except ValueError: return d


def attr(tag, k, d=""):
    m = re.search(rf'\b{k}="([^"]*)"', tag or "")
    return m.group(1) if m else d


def code(x):
    m = re.search(r'<RENLONG code="(-?\d+)"', x or "")
    return m.group(1) if m else "?"


def reward(x):
    a = re.search(r"<award.*?</award>", x or "", re.S)
    return re.sub(r"<(cardlist|proplist|chipbag)></\1>|<(\w+)>0</\2>|<dropid>\d+</dropid>", "", a.group(0))[:300] if a else ""


def client_version():
    """The server refuses requests from an outdated client version, so follow the published one."""
    try:
        with urllib.request.urlopen(urllib.request.Request(BASE + "/game/version", headers={"User-Agent": "Dalvik/2.1.0"}), timeout=20) as r:
            m = re.search(r'"clientVersion":\s*"([^"]+)"', r.read().decode("utf-8", "replace"))
            return m.group(1) if m else "3.0"
    except Exception:
        return "3.0"


VERSION = client_version()


class Client:
    def __init__(self):
        self.uid = self.sid = None

    def _post(self, path, params):
        req = urllib.request.Request(BASE + path, data=urllib.parse.urlencode(params).encode(),
                                     headers={"User-Agent": "Dalvik/2.1.0", "Accept": "application/xml"})
        last = None
        for i in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.read().decode("utf-8", "replace")
            except Exception as e:      # network hiccup: retry reads; never echo details publicly
                last = e; time.sleep(3 + 3 * i)
        raise Stop("network: " + type(last).__name__)

    def login(self):
        x = self._post("/xk_w_login", {"Cmd": 2, "Version": VERSION, "Session": "", "ServerID": ZONE, "Uid": 0, "UserName": USER, "Password": PASS})
        if code(x) != "0": raise Stop("login refused " + code(x))
        self.uid, self.sid = g(x, "userid"), g(x, "session")
        y = self.call("/rl_w_login2", 1)
        if code(y) != "0" or g(y, "hasreg") != "1": raise Stop("enter refused " + code(y))
        self.uid, self.sid = g(y, "uid"), g(y, "session")

    def call(self, path, cmd, **extra):
        p = {"Cmd": cmd, "Uid": self.uid, "Session": self.sid, "Clinettime": time.strftime("%Y/%m/%d %X %A"),
             "Platform": "android", "Version": VERSION, "Pt": 1503, "ServerID": ZONE, "GroupID": 3}
        p.update(extra)
        x = self._post(path, p)
        time.sleep(PACE)
        return x


C = Client()


def do(step, path, cmd, **extra):
    """A state-changing call that is expected to succeed."""
    x = C.call(path, cmd, **extra)
    ok = code(x) == "0"
    bump(step, ok)
    note(step, path, cmd, extra, "->", code(x), g(x, "message"), reward(x))
    return x if ok else ""


def me():
    x = C.call("/rl_r_mainpage", 1)
    if code(x) != "0": raise Stop("main refused " + code(x))
    return {k: gi(x, k) for k in ("level", "exp", "gold", "silver", "curaction", "pk_action", "attacklow", "defenselow", "chakralow")}


GOLD = None


def guard(where):
    """Abort the whole run if premium currency ever goes down."""
    global GOLD
    cur = me()["gold"]
    if GOLD is not None and cur < GOLD:
        note("ALERT premium currency dropped", GOLD, "->", cur, "after", where)
        raise Stop("guard tripped after " + where)
    GOLD = cur


# ---------------------------------------------------------------- claims
def claims():
    x = C.call("/rl_x_small_activity", 7, page=1)
    for it in re.findall(r"<item>(.*?)</item>", x, re.S):
        if g(it, "status") == "0": do("sign", "/rl_x_small_activity", 8, SignId=g(it, "sign_id"))
    x = C.call("/rl_r_vip_daily_gift", 1)
    if code(x) == "0" and attr(re.search(r"<vipgift[^>]*>", x).group(0) if "<vipgift" in x else "", "claimed") == "0":
        do("gift", "/rl_w_vip_daily_gift", 1)
    packs()
    x = C.call("/rl_x_award_msg", 1)
    if code(x) == "0" and re.search(r"<msglist>.*?<id>", x, re.S): do("mail", "/rl_x_award_msg", 3)
    x = C.call("/beast_r_silverconsume", 1)
    for i, st in re.findall(r'<item id="(\d+)" cash="\d+" status="(\d+)"', x):
        if st == "1": do("spend-tier", "/beast_w_silverconsume", 1, ID=i)
    chests()


def packs():
    x = C.call("/rl_r_activity", 9000)
    if code(x) != "0": return
    rest = x.split("</conf>")[-1]
    m = re.search(r'<activity desc="conlogin"[^>]*>', rest)
    if m and attr(m.group(0), "got") == "0":
        do("streak", "/rl_w_activity", 9100, ActType=5, ActID=1, SubID=min(int(attr(m.group(0), "condays", "1")), 7))
    for typ in ("1", "2"):
        blk = re.search(rf'<activity type="{typ}"[^>]*>(.*?)</activity>', rest, re.S)
        for sub in re.findall(r'<sub subid="(\d+)"', blk.group(1) if blk else ""):
            do("pack", "/rl_w_activity", 9100, ActType=typ, ActID=typ, SubID=sub)


def chests():
    x = C.call("/rl_r_dailytask", 1)
    for i, st in re.findall(r'<award id="(\d+)" cost="\d+" status="(\d+)"', x):
        if st == "4": do("chest", "/rl_r_dailytask", 2, AwardID=i)
    x = C.call("/rl_r_multiple_task", 1)
    for i in re.findall(r'<task id="(\d+)"[^>]*can_recv="1"', x):
        do("bonus", "/rl_r_multiple_task", 2, AwardID=i)
    return C.call("/rl_r_dailytask", 1)


# ---------------------------------------------------------------- free daily actions
def freebies():
    x = C.call("/rl_r_wheel", 1401)
    if code(x) == "0" and gi(x, "freetimes") > 0 and gi(x, "lasttime") > 0: do("wheel", "/rl_w_wheel", 1400)
    x = C.call("/rl_x_small_activity", 12)
    if code(x) == "0" and gi(x, "left_free_count") > 0: do("trove", "/rl_x_small_activity", 13)
    gate()
    x = C.call("/rl_r_comm", 3)
    for _ in range(8):
        if code(x) != "0" or gi(x, "mylife") <= 0 or gi(x, "resttime") <= 0: break
        ids = re.findall(r"<npc><id>(\d+)", x)
        pos = max(1, min(gi(x, "npcpos", 1), len(ids)))
        if not ids or not do("rps", "/rl_w_comm", 4, GambleType=1, GambleMustWin=0, GambleNPCID=ids[pos - 1], MoraChoice=1 + int(time.time()) % 3): break
        x = C.call("/rl_r_comm", 3)


def gate():
    for _ in range(4):
        x = C.call("/rl_w_eight_gate", 3, version=2)
        if code(x) != "0": return
        if gi(x, "uncollect_soul") > 0:
            if gi(x, "free_left_count") > 0 and gi(x, "multiplications_used") == 0:
                do("gate-x", "/rl_w_eight_gate", 5, multitype=2, version=2)
            do("gate-take", "/rl_w_eight_gate", 6, version=2)
            continue
        if gi(x, "left_count") <= 0 or me()["silver"] < 50000: return
        if not do("gate", "/rl_w_eight_gate", 4, traintype=1, version=2): return


def extras():
    """Daily tasks that only need free things: the free recruit and opening chests with keys we already hold."""
    prog = dict(re.findall(r'<task id="(\d+)" process="(\d+)"', C.call("/rl_r_dailytask", 1)))
    if int(prog.get("14", "0")) < 1:
        x = C.call("/rl_w_recruit", 1900, Type=1, Free=1)      # refused by the server until the free timer is ready
        note("draw", code(x), g(x, "message"), reward(x)[:120])
        if code(x) == "0": bump("draw")
    left = 3 - int(prog.get("15", "0"))
    for gid in ("22",):                                        # only gold chests count for the daily task (seen 2026-11-27)
        while left > 0:
            c = C.call("/rl_w_propuse", 1804)
            tag = next((i for i in re.findall(r"<item [^>]*>", c) if attr(i, "propid") == gid), "")
            if int(attr(tag, "amount", "0") or 0) <= 0: break   # no key: opening would cost premium currency
            if not do("box", "/rl_w_propuse", 1803, Goodsid=gid): break
            left -= 1


# ---------------------------------------------------------------- line-up (order of the team against one opponent)
# A fight is a chain of duels in slot order: our attack is spent against their defence, the survivor meets the next card.
# Element cycle 1>2>3>5>4>1: an attacker facing the element that beats it loses part of its attack,
# an attacker that beats the defender gains a share of the defender's defence.  So the order matters.
BEATS = {(1, 2), (2, 3), (3, 5), (5, 4), (4, 1)}
SLOT_FIELDS = (("weaponid", 2301), ("armorid", 2302), ("decoratorid", 2303), ("markid", 2304), ("ninjintsu1seq", 2305),
               ("ninjintsu2seq", 2306), ("ninjintsu3seq", 2307), ("ninjintsu4seq", 2308))
SHIFT_AFTER = int(os.environ.get("SHIFT_AFTER") or 30)   # tries with the player's own order before the bot reorders


def lineup():
    x = C.call("/rl_r_ninjalist", 1)
    m = re.search(r"<ninjalist>(.*?)</ninjalist>", x, re.S)
    if code(x) != "0" or not m: raise Stop("line-up unreadable")
    return [{k: gi(n, k) for k in ("seq", "ninjaid") + tuple(f for f, _ in SLOT_FIELDS)} for n in re.findall(r"<ninja>(.*?)</ninja>", m.group(1), re.S)]


def slot_set(cmd, seq, old, new):
    x = C.call("/rl_w_ninjalist", cmd, TeamId=0, Seq=seq, OldID=old, NewID=new)
    if code(x) != "0": raise Stop("line-up step refused %s %s" % (cmd, code(x)))


def swap_slots(a, b, spare):
    """Exchange everything two slots hold: the card, its three items, its seal and its four techniques."""
    slots = {s["seq"]: s for s in lineup()}
    A, B = slots[a], slots[b]
    def pieces(fields):
        for f, cmd in fields:
            va, vb = A[f], B[f]
            if va == vb: continue
            if va: slot_set(cmd, b, vb, va)              # equipping a piece worn elsewhere moves it; the old piece goes to the bag
            if vb: slot_set(cmd, a, 0, vb)
    seal = [x for x in SLOT_FIELDS if x[0] == "markid"]
    pieces(seal)                                         # first: if this is refused, nothing else has moved yet
    slot_set(2300, b, B["ninjaid"], spare)               # a card cannot be moved directly: go through a spare one
    slot_set(2300, a, A["ninjaid"], B["ninjaid"])
    slot_set(2300, b, spare, A["ninjaid"])
    pieces([x for x in SLOT_FIELDS if x[0] != "markid"])
    now = {s["seq"]: s for s in lineup()}
    keys = ("ninjaid",) + tuple(f for f, _ in SLOT_FIELDS)
    if any(now[a][k] != B[k] or now[b][k] != A[k] for k in keys): raise Stop("line-up differs from plan")


def arrange(order):
    """Put the cards (bag ids) into the first slots in the given order, each with its own gear."""
    bag = C.call("/rl_r_next_bag", 1)
    cur = lineup()
    used = {s["ninjaid"] for s in cur}
    spare = next((gi(c, "seq") for c in re.findall(r"<card>(.*?)</card>", bag, re.S) if g(c, "type") == "1" and gi(c, "seq") not in used), 0)
    if not spare: raise Stop("no spare card for line-up")
    filled = [s["seq"] for s in cur if s["ninjaid"]]
    for seq, want in zip(filled, order):
        now = {s["seq"]: s["ninjaid"] for s in lineup()}
        if now[seq] == want: continue
        other = next(k for k, v in now.items() if v == want)
        swap_slots(seq, other, spare)


def settle(snap):
    """Bring the team back to a saved state exactly: card order first, then every single piece."""
    arrange([s["ninjaid"] for s in snap if s["ninjaid"]])
    want = {s["seq"]: s for s in snap}
    for f, cmd in SLOT_FIELDS:
        for seq in sorted(want, key=lambda q: -want[q][f]):          # wanted pieces first (a move empties its old slot)
            have = next(s[f] for s in lineup() if s["seq"] == seq)   # read again each time: earlier moves change other slots
            if have != want[seq][f]: slot_set(cmd, seq, have, want[seq][f])
    now = lineup()
    if now != snap: raise Stop("line-up not restored")


def sides(x):
    """Our cards (bag id, expected attack, element) and theirs (defence, element) as one fight reported them."""
    def cards(tag):
        m = re.search(r"<%s><ninjalist>(.*?)</ninjalist>" % tag, x, re.S)
        return re.findall(r"<ninja>(.*?)</ninja>", m.group(1), re.S) if m else []
    mine = [(gi(n, "bagid"), (gi(n, "low") + gi(n, "high")) / 2, gi(n, "attri")) for n in cards("killer")]
    foes = [(gi(n, "end") or gi(n, "high"), gi(n, "attri")) for n in cards("guard")]
    return mine, foes


def outcome(mine, foes):
    """Expected margin of the duel chain: positive = attack left over after their last card falls."""
    i = j = 0
    A, D = mine[0][1], foes[0][0]
    while True:
        pair = (mine[i][2], foes[j][1])
        hit = A * 0.65 if (pair[1], pair[0]) in BEATS else A + 0.15 * D if pair in BEATS else A
        if hit > D:
            A = hit - D; j += 1
            if j == len(foes): return A + sum(m[1] for m in mine[i + 1:])
            D = foes[j][0]
        else:
            D -= hit; i += 1
            if i == len(mine): return -(D + sum(f[0] for f in foes[j + 1:]))
            A = mine[i][1]


def best_order(x):
    mine, foes = sides(x)
    if not mine or not foes:
        note("line-up: fight not readable", len(mine), len(foes), re.sub(r"<roundlist>.*", "", x, flags=re.S)[:2500]); return None
    base = outcome(mine, foes)
    if len(mine) <= 7:
        top = max(itertools.permutations(mine), key=lambda p: outcome(p, foes))
    else:                                                # too many orders to list: improve by exchanging two cards at a time
        top, score = list(mine), base
        while True:
            best = None
            for i in range(len(top)):
                for j in range(i + 1, len(top)):
                    top[i], top[j] = top[j], top[i]
                    v = outcome(top, foes)
                    if v > score + 1e-6 and (best is None or v > best[0]): best = (v, i, j)
                    top[i], top[j] = top[j], top[i]
            if not best: break
            score, i, j = best; top[i], top[j] = top[j], top[i]
    gain = outcome(top, foes) - base
    note("line-up: now", [m[0] for m in mine], "margin", int(base), "best", [m[0] for m in top], "margin", int(base + gain),
         "elements", [m[2] for m in top], "vs", [f[1] for f in foes])
    return [m[0] for m in top] if gain > 0.02 * sum(f[0] for f in foes) else None


def beaten(x):
    m = re.search(r"<preview[^>]*>", x)
    return not m or attr(m.group(0), "result") != "1"


def fell(x):
    m = re.search(r"<preview[^>]*>", x)
    return bool(m) and attr(m.group(0), "result") == "0"


def siege(fight, lost):
    """Retry one fight up to TRIES times; after SHIFT_AFTER losses reorder the team against this opponent.
    The player's own order is always put back afterwards."""
    home, x, n = None, "", 0
    try:
        for n in range(1, TRIES + 1):
            x = fight()
            if code(x) != "0" or not lost(x): return x, n
            if n == SHIFT_AFTER and os.environ.get("SHIFT", "1") != "0":
                order = best_order(x)
                if order:
                    home = lineup()
                    note("line-up: player state", home, "-> trying", order)
                    pace = PACE
                    try:
                        globals()["PACE"] = 0.15
                        arrange(order)
                    except Stop as e:
                        note("line-up: change not possible,", e)
                    finally:
                        globals()["PACE"] = pace
        return x, n
    finally:
        if home:
            try:
                settle(home)
            except Exception:                            # session lost in the middle: sign in again, the order must go back
                C.login(); settle(home)
            note("line-up: player state restored")


# ---------------------------------------------------------------- towers ("Battles")
def tower():
    d = C.call("/rl_r_dup", 7002)
    if code(d) != "0": return
    for i in re.findall(r'<milestone id="(\d+)"[^>]*status="ready"', d):
        do("tower-star", "/rl_w_dup", 3101, AwardID=i)
    cnt = re.search(r"<dup_count>.*?</dup_count>", d, re.S)
    remain = gi(cnt.group(0), "remain") if cnt else 0
    ok = [i + 1 for i, x in enumerate(re.findall(r"<dup [^>]*>", d)) if attr(x, "selectable") == "2"]
    if remain > 0 and ok:                                # daily sweeps go to the highest cleared towers
        do("sweep", "/rl_w_dup", 3102, DupId="|".join(str(i) for i in ok[-remain:]))
    head = re.search(r"<duplist[^>]*>", d)
    if not head: return
    top = int(attr(head.group(0), "maxchap", "0"))
    prog = {int(g(x, "chapid", "0")): gi(x, "process") for x in re.findall(r"<dup>(.*?)</dup>", d, re.S)}
    for ch in range(1, top + 1):                         # every floor of every tower can be fought once a day
        frontier = ch == top
        for r in range(max(1, prog.get(ch, 1)) if frontier else 1, 8):   # on the frontier tower "process" is the floor to fight next
            fight = lambda: C.call("/rl_w_dup", 3100, Chap=ch, Round=r)
            x, tries = siege(fight, beaten) if frontier else (fight(), 1)    # results vary from fight to fight: retry the frontier
            if code(x) != "0" or beaten(x):
                if frontier: note("tower", ch, r, "not passed after", tries, "tries", code(x), g(x, "message"))
                break
            bump("tower"); note("tower", ch, r, "won on try", tries, reward(x))


def push():
    """Main story frontier: a lost fight costs nothing, so retry it many times each run and keep going while we win."""
    for _ in range(12):
        m = re.search(r"<chapinfo[^>]*>", C.call("/rl_r_adventure", 1))
        if not m: return
        ch, st, pos = attr(m.group(0), "currentchap"), attr(m.group(0), "currentstage"), attr(m.group(0), "pos")
        x, tries = siege(lambda: C.call("/rl_w_pve", 3, ChapID=ch, StageID=st, Pos=pos, WastCashBoss=0), fell)
        if code(x) != "0":
            note("push stop", ch, st, pos, code(x), g(x, "message")); return
        if fell(x):
            note("push: not passed", ch, st, pos, "after", tries, "tries"); return
        bump("push"); note("push: won", ch, st, pos, "on try", tries, reward(x)[:120])


# ---------------------------------------------------------------- stamina
def levels():
    with open(os.path.join(HERE, "levels.csv")) as f:
        return {int(r["level"]): (int(r["need"]), int(r["cap"])) for r in csv.DictReader(f)}


def story(limit=60):
    stuck = 0
    for _ in range(limit):
        a = C.call("/rl_r_adventure", 1)
        m = re.search(r"<chapinfo[^>]*>", a)
        if not m: return
        ch, st, pos = attr(m.group(0), "currentchap"), attr(m.group(0), "currentstage"), attr(m.group(0), "pos")
        before = me()["curaction"]
        x = C.call("/rl_w_pve", 3, ChapID=ch, StageID=st, Pos=pos, WastCashBoss=0)
        if code(x) != "0":
            note("story stop", ch, st, pos, code(x), g(x, "message")); return
        p = re.search(r"<pve[^>]*>", x)
        after = int(attr(p.group(0), "curaction", str(before))) if p else before
        moved = p and (attr(p.group(0), "curstage"), attr(p.group(0), "pos")) != (st, pos)
        bump("story"); note("story", ch, st, pos, "stamina", before, "->", after, reward(x))
        stuck = 0 if (moved or after != before) else stuck + 1
        if stuck >= 1:                                   # frontier fight lost: spend stamina on an earlier stage instead
            note("story: frontier not passable now, replaying earlier stage"); replay(int(ch), int(st), limit); return


def back(ch, st):
    """The stage before (ch, st): the previous chapter is entered at its last stage, not its first."""
    if st > 1: return ch, st - 1
    if ch <= 1: return 0, 0
    ids = [int(i) for i in re.findall(r'<stage id="(\d+)" unlocked="1"', C.call("/rl_r_next_story", 1, Chapter=ch - 1, Stage=1))]
    return ch - 1, max(ids or [1])


def replay(ch, st, limit):
    """Spend stamina on stages before (ch, st); when a stage has only its boss left, go one stage further back."""
    ch, st = back(ch, st)
    backs = 0
    for _ in range(limit):
        if ch < 1 or backs > 60: return
        s = C.call("/rl_r_next_story", 1, Chapter=ch, Stage=st)
        nodes = [n for n in re.findall(r"<node[^>]*>", s) if attr(n, "available") == "1" and attr(n, "boss") == "0"]
        if not nodes:
            ch, st = back(ch, st); backs += 1; continue
        n = max(nodes, key=lambda q: int(attr(q, "position_id", "0")))
        if me()["curaction"] < int(attr(n, "stamina_cost", "999")): return
        x = C.call("/rl_w_pve", 3, ChapID=ch, StageID=st, Pos=attr(n, "position_id"), WastCashBoss=0)
        if code(x) != "0":
            note("replay stop", code(x), g(x, "message")); return
        bump("replay"); note("replay", ch, st, attr(n, "position_id"), reward(x))


def burn():
    """Daytime: stamina must never sit at the cap, so spend what has regenerated (no refills, no pill)."""
    if me()["curaction"] < 60: return
    m = re.search(r"<chapinfo[^>]*>", C.call("/rl_r_adventure", 1))
    if m: replay(int(attr(m.group(0), "currentchap")), int(attr(m.group(0), "currentstage")), 80)


def noodles():
    """Free refill: only worth taking when stamina is nearly empty (it sets stamina to the cap)."""
    x = C.call("/rl_r_next_ichiraku", 1)
    m = re.search(r"<ichiraku[^>]*>", x)
    if m and attr(m.group(0), "available") == "1" and int(attr(m.group(0), "remaining", "0")) > 0 and me()["curaction"] < 10:
        return bool(do("noodles", "/rl_w_ramen", 1))
    return False


# ---------------------------------------------------------------- versus players (only when clearly stronger)
def safe(mine, a, d, c):
    return mine["attacklow"] >= RATIO * a and mine["defenselow"] >= RATIO * d and mine["chakralow"] >= RATIO * c


def spar():
    """Targets sorted by silver; fight one only if our attack beats its defense and it is not stronger than us.
    Up to 5 fights per target; spar points are refilled with pills up to the daily pill limit."""
    mine = me()
    lim = C.call("/rl_r_energy_limits", 1)
    tag = re.search(r"<hyourou[^>]*>", lim)
    pills_left = int(attr(tag.group(0), "rest", "0")) if tag else 0
    stock = {i: int(c) for i, c in re.findall(r'<tool id="(\d+)" count="(\d+)"', lim)}
    x = C.call("/rl_r_pk", 1600, Times=1)
    cand = []
    for u in re.findall(r"<user>(.*?)</user>", x, re.S):
        if mine["attacklow"] > gi(u, "defenseHigh") and gi(u, "attackhigh") < mine["attacklow"]:
            cand.append((gi(u, "coin"), g(u, "id")))
    cand.sort(reverse=True)
    note("spar candidates", len(cand), "pills left today", pills_left, "top", cand[:3])
    hours = {h.strip() for h in os.environ.get("PILL_HOURS", "").split(",") if h.strip()}
    # outside the pill hours a pill is spent only on a rich target (expected take per fight >= BIG_TAKE),
    # so that it is reached before it spends its silver
    off = bool(hours) and str(time.gmtime(time.time() + 7 * 3600).tm_hour) not in hours
    big = int(os.environ.get("BIG_TAKE") or 1000000)
    if pills_left > 0 and not off and os.environ.get("BUY_PILLS") == "1" and cand:
        want = pills_left - stock.get("6", 0)            # full-refill pills cost 10 premium each; allowed by the player
        if want > 0:
            g0 = me()["gold"]
            r = do("pillbuy", "/rl_w_shopbuy", 1700, Goodsid=6, Count=want)
            g1 = me()["gold"]
            note("pillbuy", want, "premium", g0, "->", g1)
            if g0 - g1 > 10 * want: raise Stop("pills cost more than expected")
            if r: stock["6"] = stock.get("6", 0) + want
            globals()["GOLD"] = None
    pk, idx, losses, done = mine["pk_action"], 0, 0, {}
    while idx < len(cand):
        if pk <= 0:
            gid = next((i for i in ("6", "5") if stock.get(i, 0) > 0), None)
            if pills_left <= 0 or not gid: break
            if off and cand[idx][0] < big: break               # listed figure is the take per fight
            r = do("pill", "/rl_w_propuse", 1800, Goodsid=gid)
            if not r: break
            pills_left -= 1; stock[gid] -= 1
            pk = me()["pk_action"]
            if pk <= 0: break
            continue
        coin, uid = cand[idx]
        r = C.call("/rl_w_pvp", 2701, ToUid=uid)
        if code(r) != "0":
            note("spar skip", uid, code(r), g(r, "message")); idx += 1; continue
        pk -= 1
        m = re.search(r"<preview[^>]*>", r)
        won = bool(m) and attr(m.group(0), "result") == "1"
        bump("spar", won); note("spar", uid, "listed", coin, "win" if won else "LOSS", reward(r)[:160])
        if not won:
            losses += 1; idx += 1
            if losses >= 2:
                note("spar: two losses, stopping"); break
            continue
        done[uid] = done.get(uid, 0) + 1
        if done[uid] >= 5: idx += 1


def ladder():
    """Arena: the player accepts losses here, so spend the daily attempts a few per run."""
    for _ in range(5):
        x = C.call("/rl_r_sport", 8100)
        if code(x) != "0" or gi(x, "todayresttime") <= 0 or gi(x, "restbatter") <= 0 or gi(x, "resttime") > 0: return
        my_rank = gi(x, "rank")
        cand = []
        for u in re.findall(r"<user>(.*?)</user>", x, re.S):
            if g(u, "host") == "1": continue
            n = C.call("/rl_r_nickinfo", 5000, Nick=g(u, "nick"))
            cand.append((0 if gi(u, "rank") < my_rank else 1, gi(n, "attackhigh") + gi(n, "defenseHigh"), g(u, "rank")))
        if not cand: return
        cand.sort()                                      # better-ranked first, weakest of them first
        if not do("ladder", "/rl_w_sport", 8200, ToRank=cand[0][2]): return


# ---------------------------------------------------------------- upkeep with soft currency only
def upkeep(tasks):
    prog = dict(re.findall(r'<task id="(\d+)" process="(\d+)"', tasks or ""))
    if me()["silver"] < 200000: return
    if int(prog.get("18", "0")) < 1:
        do("stock", "/rl_w_shopbuy", 1701, Packageid=1, Count=1)



# ---------------------------------------------------------------- daily chores on spare cards (never on the team)
def stars():
    with open(os.path.join(HERE, "cards.csv")) as f:
        return {(r["kind"], r["id"]): int(r["q"]) for r in csv.DictReader(f)}


def progress():
    return {k: int(v) for k, v in re.findall(r'<task id="(\d+)" process="(\d+)"', C.call("/rl_r_dailytask", 1))}


def spare_cards():
    """Character cards that are in neither team, with their star rating; plus the one spare card kept as the practice card."""
    q = stars()
    nl = C.call("/rl_r_ninjalist", 1)
    if code(nl) != "0": raise Stop("line-up unreadable")
    used = {int(v) for v in re.findall(r"<(?:ninjaid|weaponid|armorid|decoratorid|markid|ninjintsu\dseq)>(\d+)<", nl)}
    out = []
    for c in re.findall(r"<card>(.*?)</card>", C.call("/rl_r_next_bag", 1), re.S):
        if g(c, "type") != "1" or gi(c, "seq") in used: continue
        out.append({"seq": gi(c, "seq"), "id": g(c, "id"), "q": q.get(("1", g(c, "id")), 0), "level": gi(c, "level"),
                    "grow": gi(c, "starlevel"), "life": gi(c, "newlife"),
                    "material": g(c, "id").startswith("1000") and 1 <= q.get(("1", g(c, "id")), 0) <= 2})
    keep = None
    for stars_ in (3, 2, 1):                             # the practice card is always a low card: 3 stars if one is spare, else 2, else 1
        pool = [c for c in out if c["q"] == stars_]
        room = [c for c in pool if c["level"] < 50] or pool    # a card at the level cap cannot take level-ups any more
        if room:
            keep = max(room, key=lambda c: (c["level"], c["grow"], -c["seq"])); break
    return out, keep


def fresh(c):
    return c["level"] <= 1 and c["grow"] == 0 and c["life"] == 0 and not c["material"]


def chores():
    """Growth x5 with one small stone on the practice card, refine spare 3-star cards, level the practice card with low cards."""
    prog = progress()
    cards, keep = spare_cards()
    if not keep:
        note("chores: no spare low card to practise on"); return
    for _ in range(max(0, 5 - prog.get("5", 0))):
        x = C.call("/rl_w_star", 1, ReadyCard=keep["seq"], StarStoneID=7, StarStoneNum=1, StarStoneExtID=0, StarStoneExtNum=0)
        bump("grow1", code(x) == "0")
        if code(x) != "0":
            note("grow1 stop", code(x), g(x, "message")); break
    if prog.get("7", 0) < 3:
        three = [c["seq"] for c in cards if c["q"] == 3 and fresh(c) and c["seq"] != keep["seq"]]
        four = [c["seq"] for c in cards if c["q"] == 4 and fresh(c)]
        batch = three if len(three) >= 3 else three + four[:3 - len(three)]
        done = 0
        for i in range(0, len(batch), 20):
            x = C.call("/rl_x_mystery_shop", 3, BagId="|".join(str(v) for v in batch[i:i + 20]))
            if code(x) != "0":
                note("refine stop", code(x), g(x, "message")); break
            done += len(batch[i:i + 20]); bump("refine")
        note("refine:", done, "cards (3-star", len(three), ", 4-star used", max(0, len(batch) - len(three)), ")")
    # level-ups: three low cards at a time into the practice card; all 1-2 star spares may go
    need = max(0, 3 - prog.get("20", 0))
    mats = sorted((c for c in cards if c["seq"] != keep["seq"] and c["q"] in (1, 2) and (c["material"] or fresh(c))), key=lambda c: (c["q"], c["seq"]))   # never a card of 3 stars or more
    mats = [str(c["seq"]) for c in mats]
    fed = 0
    while len(mats) >= 3 and (need > 0 or os.environ.get("FEED_ALL", "0") == "1"):
        size = 3 if need > 0 else min(30, len(mats))
        lst = ",".join(mats[:size])
        p = C.call("/rl_r_next_levelup", 1, SRCBagID=keep["seq"], EATCardsBagIDList=lst)
        tag = re.search(r"<preview[^>]*>", p)
        if code(p) != "0" or not tag or attr(tag.group(0), "applied_exp") != attr(tag.group(0), "material_exp"):
            note("level-up stop: practice card cannot take more", code(p), g(p, "message")); break
        if not do("levelup", "/rl_w_next_strengthen", 1, SRCBagID=keep["seq"], EATCardsBagIDList=lst, Quote=attr(tag.group(0), "quote")): break
        mats = mats[size:]; fed += size; need -= 1
    note("chores: practice card", keep["seq"], "fed", fed, "low cards; left", len(mats))


def tidy():
    """Bag clean-up: per card class, feed every unused low card into one spare 4-5 star card of the same class.
    Low = level 1, never grown or reborn, not worn by either team: characters of 1-2 stars (not the shop's material cards),
    weapons, armour, trinkets and techniques of 1-3 stars.  Cards whose rating is unknown are left alone."""
    if os.environ.get("TIDY", "1") == "0": return
    q = stars()
    nl = C.call("/rl_r_ninjalist", 1)
    if code(nl) != "0": raise Stop("line-up unreadable")
    used = {int(v) for v in re.findall(r"<(?:ninjaid|weaponid|armorid|decoratorid|markid|ninjintsu\dseq)>(\d+)<", nl)}
    cards = []
    for c in re.findall(r"<card>(.*?)</card>", C.call("/rl_r_next_bag", 1), re.S):
        t = g(c, "type")
        if t not in ("1", "2", "3", "4", "6") or gi(c, "seq") in used: continue
        cards.append({"t": t, "seq": gi(c, "seq"), "q": q.get(("1" if t == "1" else "6" if t == "6" else "e", g(c, "id")), 0), "level": gi(c, "level"),
                      "plain": gi(c, "starlevel") == 0 and gi(c, "newlife") == 0,
                      "material": t == "1" and g(c, "id").startswith("1000") and 1 <= q.get(("1", g(c, "id")), 0) <= 2})
    total = {}
    for t in ("1", "2", "3", "4", "6"):
        top = 2 if t == "1" else 3
        junk = [c["seq"] for c in sorted(cards, key=lambda c: (c["q"], c["seq"]))
                if c["t"] == t and (c["level"] <= 1 or t != "1") and c["plain"] and not c["material"] and 1 <= c["q"] <= top]   # shop-bought material cards stay; gear and techniques of 3 stars or less go whatever their level
        hosts = sorted((c for c in cards if c["t"] == t and c["q"] in (4, 5) and c["level"] < 50 and not c["material"]), key=lambda c: (-c["level"], c["q"], c["seq"]))
        fed = 0
        for host in hosts:
            while len(junk) >= 3:
                lst = ",".join(str(v) for v in junk[:30])
                p = C.call("/rl_r_next_levelup", 1, SRCBagID=host["seq"], EATCardsBagIDList=lst)
                tag = re.search(r"<preview[^>]*>", p)
                if code(p) != "0" or not tag or attr(tag.group(0), "applied_exp") != attr(tag.group(0), "material_exp"): break   # this card is full: next one
                x = C.call("/rl_w_next_strengthen", 1, SRCBagID=host["seq"], EATCardsBagIDList=lst, Quote=attr(tag.group(0), "quote"))
                if code(x) != "0":
                    note("tidy stop", t, code(x), g(x, "message")); break
                fed += len(junk[:30]); junk = junk[30:]; bump("tidy")
            if len(junk) < 3: break
        total[t] = (fed, len(junk), len(hosts))
    note("tidy: class -> (fed, low cards left, spare 4-5 star cards available)", total)


def drill():
    """Potential training on the chosen card: five plain rolls a day, and a roll is saved only when all three stats rise."""
    want = [v.strip() for v in os.environ.get("DRILL", "").split(",") if v.strip()]
    if not want: return
    left = 5 - progress().get("12", 0)
    if left <= 0: return
    bag = C.call("/rl_r_next_bag", 1)
    found = [(gi(c, "starlevel"), gi(c, "seq")) for c in re.findall(r"<card>(.*?)</card>", bag, re.S) if g(c, "type") == "1" and g(c, "id") in want]
    if not found:
        note("drill: card not found"); return
    card = max(found)[1]
    saved = 0
    for _ in range(left):
        x = C.call("/rl_x_develop", 2, BagId=card, CostId=1)       # CostId 1 = one pill, no premium currency
        tag = re.search(r"<add_num[^>]*>", x)
        if code(x) != "0" or not tag:
            note("drill stop", code(x), g(x, "message")); break
        a, d, c = (int(attr(tag.group(0), k, "0")) for k in ("att", "def", "ckr"))
        bump("drill")
        if a > 0 and d > 0 and c > 0:
            if do("drill-save", "/rl_x_develop", 3, BagId=card): saved += 1
        note("drill", card, "roll", a, d, c, "saved" if a > 0 and d > 0 and c > 0 else "not saved")
    note("drill: saved", saved)


def seals(final=False):
    """Every complete set is started (ten-minute timer, never skipped for a fee). A finished seal is claimed when its
    fragments would still allow the next synthesis (a claim uses one of each), and then started again.
    Other finished seals are kept in reserve and claimed only as far as today's two-claim task still needs them."""
    def read():
        p = C.call("/rl_r_next_plunder", 1)
        return [(attr(h, "id"), attr(h, "state"), int(attr(h, "resttime", "0") or 0), [int(attr(f, "count", "0")) for f in re.findall(r"<fragment [^>]*>", body)])
                for h, body in re.findall(r"(<seal [^>]*>)(.*?)</seal>", p, re.S)]
    def start_all():
        for sid, st, _, _ in read():
            if st != "complete": continue
            x = C.call("/rl_w_markchip", 2800, MarkID=sid, UseCash=0)
            note("seal start", sid, code(x), g(x, "message") or attr(x, "message"))
            if code(x) != "0": break
    def claim(sid, why):
        x = C.call("/rl_w_markchip", 2801, MarkID=sid, UseCash=0)
        note("seal claim", sid, why, code(x), g(x, "message") or attr(x, "message"))
        if code(x) == "0": bump("seal")
        return code(x) == "0"
    need = 2 - progress().get("3", 0)
    for round_ in range(2):
        start_all()
        ready = [(sid, cnt) for sid, st, _, cnt in read() if st == "ready"]
        for sid, cnt in ready:
            if cnt and min(cnt) >= 2 and claim(sid, "repeatable"): need -= 1
        for sid, cnt in ready:
            if need <= 0: break
            if not (cnt and min(cnt) >= 2) and claim(sid, "for the daily task"): need -= 1
        start_all()
        if not final or need <= 0 or round_: return
        rest = [r for _, st, r, _ in read() if st == "waiting"]
        if not rest or min(rest) > 660: return
        time.sleep(min(rest) + 5)


def office():
    """Village position: take the daily officer pack when its timer is over; challenge for the position again if it was lost."""
    seat = os.environ.get("OFFICE", "").strip()
    x = C.call("/rl_r_countrynew", 7100)
    if code(x) != "0": return
    mine = next((i for i, u in re.findall(r"<offical><id>(\d+)</id><nick>[^<]*</nick><uid>(\d+)</uid>", x) if u == str(C.uid)), "")
    if mine:
        pack = re.search(r"<pack>(.*?)</pack>", x, re.S)
        if pack and gi(pack.group(1), "canget") == 1:
            do("office-pack", "/rl_w_countrynew", 4003, Offical=mine)
        return
    if not seat: return
    gold = me()["gold"]
    r = C.call("/rl_w_countrynew", 4002, Offical=seat)
    bump("office-fight", code(r) == "0"); note("office: position lost, challenge", seat, code(r), g(r, "message"), re.sub(r"<roundlist>.*?</roundlist>", "", r, flags=re.S)[60:300])
    if me()["gold"] != gold: raise Stop("office challenge cost premium")


def grow():
    """Growth of team cards, as the game's own auto mode does it: 4 stones per try until the wanted level.
    GROW = "<level>:<stones per card>"; one card a day (the least grown one), small stones below level 5, big ones from there."""
    spec = os.environ.get("GROW", "").strip()
    if not spec: return
    target, cap = (int(v) for v in spec.split(":"))
    prog = dict(re.findall(r'<task id="(\d+)" process="(\d+)"', C.call("/rl_r_dailytask", 1)))
    if int(prog.get("5", "0")) >= 5 and os.environ.get("FORCE") != "1": return              # already done today (by an earlier run or by the player)
    best = None
    for s in lineup():
        if not s["ninjaid"]: continue
        m = re.search(r"<growth[^>]*>", C.call("/rl_r_next_growth", 1, ReadyCard=s["ninjaid"]))
        if not m: continue
        lv = int(attr(m.group(0), "level", "0"))
        if lv < min(target, int(attr(m.group(0), "maximum", "0"))) and (best is None or lv < best[0]): best = (lv, s["ninjaid"], m.group(0))
    if not best:
        note("grow: every team card is at", target); return
    lv, card, head = best
    stock = {7: int(attr(head, "stone_i", "0")), 8: int(attr(head, "stone_iii", "0"))}
    start, spent, tries = lv, 0, 0
    while lv < target and spent + 4 <= cap:
        stone = 7 if lv < 5 else 8
        if stock[stone] < 4: break
        x = C.call("/rl_w_star", 1, ReadyCard=card, StarStoneID=stone, StarStoneNum=4, StarStoneExtID=0, StarStoneExtNum=0)
        root = re.search(r"<RENLONG[^>]*>", x)
        if code(x) != "0" or not root:
            note("grow stop", code(x), g(x, "message")); break
        lv = int(attr(root.group(0), "currentLevel", str(lv)))
        stock[stone] -= 4; spent += 4; tries += 1; bump("grow")
    note("grow: card", card, "level", start, "->", lv, "tries", tries, "stones used", spent, "left", stock)


def trial():
    bag = C.call("/rl_r_next_bag", 1)
    order = [s for _, s in sorted(((gi(c, "level"), g(c, "seq")) for c in re.findall(r"<card>(.*?)</card>", bag, re.S)
                                   if g(c, "type") == "1" and not g(c, "id").startswith("1000")), reverse=True)][:8]
    for _ in range(6):
        won = False
        for seq in order:
            e = C.call("/rl_x_exam", 1)
            if code(e) != "0" or gi(e, "left_count") <= 0: return
            dead = re.findall(r"<bag_index>(\d+)", (re.search(r"<dead_list>.*?</dead_list>", e, re.S) or [""])[0] if "<dead_list>" in e else "")
            if seq in dead: continue
            if code(C.call("/rl_x_exam", 2, card_index_list=seq)) != "0": continue
            do("trial", "/rl_x_exam", 5)
            if g(C.call("/rl_x_exam", 1), "is_win") == "1":
                won = True; break
        if not won: return
        do("trial-box", "/rl_x_exam", 6, box_index=1)      # box 1 is the free one
        if not do("trial-next", "/rl_x_exam", 7): return


# ---------------------------------------------------------------- timed window
# ---------------------------------------------------------------- border (midday): soft-currency action on another village
def border():
    """One pass: collect finished rewards, clear intruders at home, and keep a soft-currency action running.
    The paid action (mode 1) is never used.  Safe to call often; does nothing outside the opening hours."""
    if os.environ.get("BORDER", "1") == "0": return
    hour = time.gmtime(time.time() + 7 * 3600).tm_hour
    u = C.call("/rl_r_frontiers_war_user_info", 1)
    if code(u) != "0": return
    for kind in (1, 2, 3, 4):                            # action reward, survival reward, yesterday's rank rewards
        r = C.call("/rl_r_frontiers_war_recv_award", kind)
        if code(r) == "0":
            bump("border-reward"); note("border reward", kind, re.sub(r"\s+", " ", r)[60:400])
    if not 12 <= hour < 15: return
    gold = me()["gold"]
    left = gi(u, "cleartimes_left")
    foes = re.findall(r"<item[^>]*>", C.call("/rl_r_frontiers_war_enemy_info", 1))
    for f in foes[:max(0, left)]:
        uid = attr(f, "id")
        if not uid: continue
        r = C.call("/rl_r_frontiers_war_clear", 1, ToUid=uid, ForceClear=1)
        bump("border-clear", code(r) == "0"); note("border clear", uid, code(r), g(r, "message"), re.sub(r"<roundlist>.*?</roundlist>", "", r, flags=re.S)[60:300])
        if me()["gold"] != gold: raise Stop("border clear cost premium")
        if code(r) != "0": break
    st = re.search(r"<user_status>(.*?)</user_status>", u, re.S)
    if st and gi(st.group(1), "status") != 0:
        note("border: action running", gi(st.group(1), "status"), "village", gi(st.group(1), "to_country"), "elapsed", gi(st.group(1), "remaining_time")); return
    w = C.call("/rl_r_warnew", 7200)
    tag = re.search(r"<preview[^>]*>", w)
    home = int(attr(tag.group(0), "myCountryID", "-1")) if tag else -1
    allies = {int(i) for i in re.findall(r"<allicountryid>(\d+)</allicountryid>", w)}
    best = None
    for c in range(0, 5):
        if c == home or c in allies: continue
        x = C.call("/rl_r_frontiers_war_info", 1, Country=c)
        if code(x) != "0": continue
        hp, cost = gi(x, "remaining_hp"), gi(x, "wander_coin")
        note("border village", c, "hp", hp, "/", gi(x, "total_hp"), "soft cost", cost, "paid cost", gi(x, "defiance_cash"))
        if hp > 0 and cost <= int(os.environ.get("BORDER_MAX") or 5000000) and (best is None or hp > best[0]): best = (hp, c, cost)
    if not best:
        note("border: no village to act on"); return
    paid = os.environ.get("BORDER_PAID") == "1" and gi(u, "taunt_left") > 0      # the player asked for the paid action twice a day
    price = gi(C.call("/rl_r_frontiers_war_info", 1, Country=best[1]), "defiance_cash") if paid else 0
    r = C.call("/rl_r_frontiers_war_attack", 1 if paid else 2, ToCountry=best[1], Switch=1)      # 1 = paid action, 2 = soft-currency action
    bump("border-paid" if paid else "border", code(r) == "0")
    note("border", "paid action" if paid else "action", "on village", best[1], "cost", price if paid else best[2], "->", code(r), g(r, "message"), re.sub(r"\s+", " ", r)[60:300])
    spent = gold - me()["gold"]
    if spent > price: raise Stop("border action cost more premium than quoted")
    if spent: globals()["GOLD"] = None


def window():
    def info():
        x = C.call("/rl_w_xiao", 1)
        return x, g(x, "inact") == "1", gi(x, "resttime", 60)
    limit = float(os.environ.get("MAX_WAIT") or 3600)
    x, open_, rest = info()
    if not open_:
        if rest > limit:
            note("window: not opening soon", rest); return
        note("window: waiting", rest)
        if rest > 180:                                   # stay off the server while waiting
            time.sleep(rest - 120); C.login(); globals()["GOLD"] = None
        t0 = time.time()
        while True:
            x, open_, rest = info()
            if open_: break
            if time.time() - t0 > 900:
                note("window: did not open", rest); return
            time.sleep(min(30, max(2, rest)))
    note("window open, rest", rest)
    for _ in range(3):                                   # soft-currency boost, capped by the server
        if not do("boost", "/rl_w_xiao", 9, AddAttackType=1): break
    end = time.time() + rest + 30
    misses = earned = hits = best = 0
    seen = 0
    while time.time() < end:
        if time.time() - seen > 150:
            seen = time.time(); border(); guard("border")
        r = C.call("/rl_w_xiao_war", 2)
        ok = code(r) == "0"
        bump("hit", ok)
        if ok:
            a = re.search(r"<award.*?</award>", r, re.S)
            c = gi(a.group(0), "coin") if a else 0
            earned += c; hits += 1; best = max(best, c)
        if not ok:
            misses += 1
            if misses % 4 == 0:                          # another login may have ended our session: sign in again
                C.login(); globals()["GOLD"] = None
        x, open_, _ = info()
        if not open_: break
        cd = gi(x, "cdresttime")
        if not ok and cd == 0: time.sleep(5)
        time.sleep(max(1, cd + 1) if cd else 1)
    x, _, _ = info()
    note("window done", {k: g(x, k) for k in ("totlehurt", "score", "rank", "coinadd")})
    note("window silver from hits:", earned, "over", hits, "hits; best single hit", best)


def war():
    def info():
        x = C.call("/rl_r_warnew", 7200)
        tag = re.search(r"<preview[^>]*>", x)
        return x, bool(tag) and attr(tag.group(0), "open") == "1", int(attr(tag.group(0), "resttime", "60") or 60) if tag else 60
    limit = float(os.environ.get("MAX_WAIT") or 3600)
    x, open_, rest = info()
    if not open_:
        if rest > limit:
            note("war: not opening soon", rest); return
        note("war: waiting", rest)
        if rest > 180:
            time.sleep(rest - 120); C.login(); globals()["GOLD"] = None
        t0 = time.time()
        while True:
            x, open_, rest = info()
            if open_: break
            if time.time() - t0 > 900:
                note("war: did not open", rest); return
            time.sleep(min(30, max(2, rest)))
    lead = rest if open_ else 0                          # "open" is already set during the countdown to the first fight
    if 0 < lead < 900:
        note("war: countdown", lead); time.sleep(lead + 2)
    note("war open", x[:700])
    t0, fails, seen = time.time(), 0, 0
    while time.time() - t0 < 46 * 60:
        x, open_, _ = info()
        if not open_: break
        u = (re.search(r"<user>.*?</user>", x, re.S) or [""])[0] if "<user>" in x else ""
        if gi(u, "restalive", 1) <= 0:
            time.sleep(60); continue                     # never buy lives; wait in case they come back
        cd = max(gi(u, "resttime"), gi(u, "fightlefttime"))    # after a lost fight there is a cooldown; attacking into it is never worth it
        if cd > 0:
            time.sleep(min(cd + 1, 120)); continue
        r = C.call("/rl_w_warnew", 4102)                 # plain attack; 4101/4103/4104 cost premium currency and are never used
        ok = code(r) == "0"
        bump("war", ok)
        if seen < 6 or not ok:
            seen += 1; note("war hit", code(r), g(r, "message"), re.sub(r"<roundlist>.*?</roundlist>", "", r, flags=re.S)[:500])
        if not ok:                                       # cooldown after a loss, or lives used up: keep coming back until the war closes
            fails += 1
            if fails % 12 == 0:
                note("war state", (re.search(r"<user>.*?</user>", x, re.S) or [""])[0][:500] if "<user>" in x else x[:300])
            time.sleep(20)
        guard("war")
    x, _, _ = info(); note("war done", (re.search(r"<user>.*?</user>", x, re.S) or [""])[0][:600] if "<user>" in x else x[:300])
    res = C.call("/rl_r_warresultnew", 8100); note("war result", res[:600])


def training():
    """Double-exp pill, then replay the latest stage we can win; refill stamina with owned noodles only."""
    global PACE
    spar(); guard("spar")                                # first thing of the day: rich targets before they spend
    prog = dict(re.findall(r'<task id="(\d+)" process="(\d+)"', C.call("/rl_r_dailytask", 1)))
    if int(prog.get("1", "0")) >= 20 and os.environ.get("FORCE") != "1":
        note("training: already done today, skipping"); return      # protects the pill and the budget from a repeated start
    lim = C.call("/rl_r_energy_limits", 1)
    tag = re.search(r"<ramen[^>]*>", lim)
    eats = int(attr(tag.group(0), "rest", "0")) if tag else 0
    stock = {i: int(c) for i, c in re.findall(r'<tool id="(\d+)" count="(\d+)"', lim)}
    a = C.call("/rl_r_adventure", 1)
    m = re.search(r"<chapinfo[^>]*>", a)
    if not m: return
    ch, st = int(attr(m.group(0), "currentchap")), int(attr(m.group(0), "currentstage"))
    stamina = me()["curaction"]
    ich = re.search(r"<ichiraku[^>]*>", C.call("/rl_r_next_ichiraku", 1))
    free = int(attr(ich.group(0), "remaining", "0")) if ich and attr(ich.group(0), "available") == "1" else 0
    state = {"eats": eats, "free": free}

    def refill():
        if state["free"] > 0:
            state["free"] -= 1
            if do("noodles", "/rl_w_ramen", 1): return True
        gid = next((i for i in ("4", "3") if stock.get(i, 0) > 0), None)
        if state["eats"] <= 0 or not gid: return False
        if not do("noodle", "/rl_w_propuse", 1800, Goodsid=gid): return False
        state["eats"] -= 1; stock[gid] -= 1
        return True

    targets = scan_bosses() if os.environ.get("HUNT", "1") != "0" else []
    boosted = os.environ.get("BOOST", "1") != "0" and bool(do("x2", "/rl_w_propuse", 1800, Goodsid=32))
    until = time.time() + 295
    PACE = 0.15
    if targets:
        try:
            hunt_fight(targets, refill)
        finally:
            PACE = 0.15
    stamina = me()["curaction"]
    backs = tries = 0
    try:
        while backs <= 80 and ch >= 1:
            s = C.call("/rl_r_next_story", 1, Chapter=ch, Stage=st)
            nodes = [n for n in re.findall(r"<node[^>]*>", s) if attr(n, "available") == "1" and attr(n, "boss") == "0"]
            if not nodes:
                note("training: nothing open in", ch, st); ch, st = back(ch, st); backs += 1; continue
            n = max(nodes, key=lambda q: int(attr(q, "position_id", "0")))   # later nodes pay more exp
            cost = int(attr(n, "stamina_cost", "999"))
            if stamina < cost:
                if not refill():                         # every refill of the day is used, boosted or not
                    note("training: out of stamina and refills"); break
                stamina = me()["curaction"]
                continue
            x = C.call("/rl_w_pve", 3, ChapID=ch, StageID=st, Pos=attr(n, "position_id"), WastCashBoss=0)
            f = re.search(r"<preview[^>]*>", x)
            lost = code(x) != "0" or (f and attr(f.group(0), "result") == "0")
            if lost and code(x) == "0" and backs == 0 and tries < 2:
                tries += 1; continue                     # frontier retries belong to the routine runs, not to the boost
            if lost:                                     # cannot win here: step back one stage
                note("training: cannot pass", ch, st, attr(n, "position_id"), code(x), g(x, "message"))
                ch, st = back(ch, st); backs += 1; continue
            pv = re.search(r"<pve[^>]*>", x)
            stamina = int(attr(pv.group(0), "curaction", str(stamina - cost))) if pv else stamina - cost
            bump("train"); note("train", ch, st, attr(n, "position_id"), "stamina", stamina, reward(x)[:120])
    finally:
        PACE = 0.5
    note("training done", me(), "boost left s", int(until - time.time()))


def closing():
    """Last run of the day: collect chests, then take every money-tree shake so the silver arrives as late as possible."""
    global GOLD
    chests()
    before = me()["gold"]; paid = 0
    most = int(os.environ.get("TREE_MAX") or 3)          # one free shake and two paid ones cover the daily task
    for _ in range(10):
        x = C.call("/rl_r_mtree", 0)
        if code(x) != "0" or gi(x, "usedTimes") >= min(most, gi(x, "timesperday")): break
        free = gi(x, "freeTimes") > 0
        if not free and gi(x, "shake_cost", 999) > 10:
            note("tree: price above 10, leaving it"); break
        if not do("tree", "/rl_w_mtree", 0): break
        paid += 0 if free else 1
    after = me()["gold"]
    note("tree: paid shakes", paid, "premium", before, "->", after)
    if before - after > 10 * paid:
        raise Stop("tree cost more than expected")
    GOLD = None                                          # the agreed tree cost is not a guard violation
    chests()
    note("after tree", me()); prize()


def scan_bosses():
    """Stage bosses whose featured reward is a whole 5-star character card (fragments, keys, techniques and equipment do not count)."""
    global PACE
    m = re.search(r"<chapinfo[^>]*>", C.call("/rl_r_adventure", 1))
    if not m: return []
    top = (int(attr(m.group(0), "currentchap")), int(attr(m.group(0), "currentstage")))
    out = []
    PACE = 0.15
    try:
        for ch in range(1, top[0] + 1):
            for st in range(1, 30):
                if (ch, st) > top: break
                s = C.call("/rl_r_next_story", 1, Chapter=ch, Stage=st)
                if code(s) != "0" or "<node" not in s: break
                for node, feat in re.findall(r"(<node [^>]*>)\s*(<featured_reward [^>]*>)?", s):
                    name = attr(feat, "name")
                    if attr(node, "boss") == "0" or attr(feat, "stars") != "5" or attr(node, "available") != "1": continue
                    if re.search(r"fragment|key", name, re.I): continue
                    if attr(feat, "type") != "1": continue           # character cards only: no techniques, no equipment
                    out.append((ch, st, attr(node, "position_id"), attr(feat, "type"), attr(feat, "id"), name, int(attr(node, "replay_gold", "999"))))
    finally:
        PACE = 0.5
    note("boss scan:", len(out), [(c, t, n) for c, t, _, _, _, n, _ in out])
    return out


def hunt_fight(targets, refill):
    """One pass over the bosses: fight each until its 5-star card drops. Paid replays stay inside GOLD_BUDGET."""
    global GOLD
    budget = int(os.environ.get("GOLD_BUDGET") or 0)
    start_gold = me()["gold"]; spent = 0; got = 0; have = set()
    for paid in (False, True):                           # first every free attempt, then paid replays where nothing dropped
        if paid and budget <= 0: break
        for ch, st, pos, typ, cid, name, price in (sorted(targets, key=lambda t: t[6]) if paid else targets):   # paid pass: cheapest replays first
            if (ch, st, pos) in have: continue
            for _ in range(40):
                x = C.call("/rl_w_pve", 3, ChapID=ch, StageID=st, Pos=pos, WastCashBoss=0)
                if code(x) == "40003":                           # free attempts used up
                    if not paid or budget - spent < price: break
                    x = C.call("/rl_w_pve", 3, ChapID=ch, StageID=st, Pos=pos, WastCashBoss=1)
                    if code(x) == "0": spent += price
                if code(x) == "240001":                          # out of stamina
                    if refill(): continue
                    note("hunt: out of stamina"); break
                if code(x) != "0":
                    note("hunt stop", ch, st, code(x), g(x, "message")); break
                f = re.search(r"<preview[^>]*>", x)
                if f and attr(f.group(0), "result") == "0":
                    note("hunt: lost at", ch, st); have.add((ch, st, pos)); break
                bump("hunt")
                if re.search(rf"<card><type>\d+</type><id>{cid}</id>", x):      # match on the card id; the listed type can differ
                    got += 1; have.add((ch, st, pos)); note("hunt: got", name, "at", ch, st, "paid so far", spent); break
    now = me()["gold"]
    note("hunt summary: bosses", len(targets), "cards", got, "paid", spent, "premium", start_gold, "->", now)
    if start_gold - now > spent + 0:
        raise Stop("hunt cost more than recorded")
    GOLD = None


def hunt():
    scan_bosses()


def prize():
    """Buy the wanted silver-shop item the moment we can afford it (PRIZE = "<item id>:<price>")."""
    spec = os.environ.get("PRIZE", "")
    if ":" not in spec: return
    iid, price = spec.split(":")
    if me()["silver"] < int(price): return
    s = C.call("/rl_r_silvershop", 1)
    tag = next((t for t in re.findall(r"<item [^>]*>", s) if attr(t, "id") == iid), "")
    if attr(tag, "price") != price or int(attr(tag, "remain", "0") or 0) <= 0:
        note("prize: not on offer as expected", tag[:160]); return
    do("prize", "/rl_w_silvershop", 1, ID=iid, Quantity=1)


def routine():
    seals(); guard("seals")
    for name, fn in (("border", border), ("office", office), ("spar", spar), ("prize", prize), ("claims", claims), ("freebies", freebies), ("extras", extras), ("tower", tower), ("ladder", ladder)):
        fn(); guard(name)
    if "story" in SKIP:
        push(); guard("push")
        burn(); guard("burn"); packs()
    if "story" not in SKIP:
        story(); guard("story")
        packs()                                          # level rewards appear right after a level-up
        if noodles():
            story(); guard("story2"); packs()
    tasks = chests()
    upkeep(tasks); guard("upkeep")
    border(); guard("border2")
    chores(); guard("chores")
    tidy(); guard("tidy")
    drill(); guard("drill")
    seals(final=True); guard("seals2")
    grow(); guard("grow")
    trial(); guard("trial")
    chests()
    note("state", me())


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "routine"
    rc = 0
    hold = os.environ.get("NOT_BEFORE", "").strip()
    if mode == "routine" and hold and time.time() < float(hold):
        print("held"); return
    try:
        C.login(); guard("start"); note("=== run", mode, me())
        {"window": window, "war": war, "border": border, "train": training, "close": closing, "hunt": hunt, "spar": spar}.get(mode, routine)()
        seals(); chests()                                # after every visit: keep seals moving, take any task chest that is ready
        guard("end")
    except Stop as e:
        rc = 1; note("STOP", e); print("stopped:", str(e).split(":")[0])
    except Exception as e:                               # never print response data publicly
        rc = 1; note("CRASH", repr(e)); print("crashed:", type(e).__name__)
    for k, (ok, bad) in STATS.items():
        print(f"{k}: ok={ok} failed={bad}")
    print("done" if rc == 0 else "finished with problems")
    sys.exit(rc)


if __name__ == "__main__":
    main()
