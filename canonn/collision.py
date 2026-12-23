"""
3D Keplerian collision prediction, ported from canonn-signals'
`orbital-relations.core.ts`. Predicts contacts between bodies, and between
bodies or rings and rings, for:

- two objects orbiting the same parent
- an object orbiting directly around a ringed body (rings only)
- a binary member and whatever orbits alongside its barycentre, including the
  members of a neighbouring binary (body to body only for the latter)

Moons of planets are not matched against anything outside their planet.

This is deliberately run off the Tkinter thread (see CollisionCalculator)
and is cancellable via a threading.Event, since the orbit search can take a
noticeable amount of wall time in pure Python.
"""

import heapq
import math
import re
import threading
import time
from datetime import datetime, timezone

from canonn.debug import Debug

AU_KM = 149597870.7
DAY_MS = 86400000.0

# Coarse orbit sampling and refinement used to find how close two orbits pass
ORBIT_COARSE_SAMPLES = 720
ORBIT_REFINE_TOPK = 6
ORBIT_REFINE_GRID = 4
ORBIT_REFINE_ITERATIONS = 10

# How far ahead contacts are searched for. Searches stop at the first contact
MAX_SEARCH_DAYS = 30 * 365.25  # never look further than this
MAX_CONJUNCTIONS = 60  # synodic periods, pairs sharing a parent
MAX_SLOW_PERIODS = 300  # binary pairs ...
MAX_FAST_PERIODS = 3333  # ... limited by their fastest orbit
MAX_EVALUATIONS = 500_000  # per pair, for orbits that keep nearly touching

MIN_STEP_MS = 30_000.0
BISECT_ITERATIONS = 30

# Ring dumps carry no thickness, Elite's rings are a little under 15km
RING_THICKNESS_KM = 15.0


def _clamp_eccentricity(e):
    return max(0.0, min(0.999, e))


def _solve_kepler(mean_anomaly_rad, e):
    e = _clamp_eccentricity(e)
    E = mean_anomaly_rad if e < 0.8 else math.pi
    for _ in range(12):
        delta = (E - e * math.sin(E) - mean_anomaly_rad) / (1 - e * math.cos(E))
        E -= delta
        if abs(delta) < 1e-12:
            break
    return E


def orbital_state_vector(a_au, e, argp_deg, inc_deg, node_deg, mean_anomaly_deg):
    """3D position (km) of a body at a given mean anomaly, ED sign convention."""
    e = _clamp_eccentricity(e)
    M = math.radians(mean_anomaly_deg % 360.0)
    E = _solve_kepler(M, e)

    a_km = a_au * AU_KM
    x_o = a_km * (math.cos(E) - e)
    y_o = a_km * math.sqrt(1 - e * e) * math.sin(E)

    # ED/Spansh ascendingNode and argOfPeriapsis are the opposite sign from
    # the standard astronomical frame.
    node = -math.radians(node_deg)
    argp = -math.radians(argp_deg)
    inc = math.radians(inc_deg)

    cn, sn = math.cos(node), math.sin(node)
    ca, sa = math.cos(argp), math.sin(argp)
    ci, si = math.cos(inc), math.sin(inc)

    x = x_o * (cn * ca - sn * sa * ci) - y_o * (cn * sa + sn * ca * ci)
    y = x_o * (sn * ca + cn * sa * ci) - y_o * (sn * sa - cn * ca * ci)
    z = x_o * (sa * si) + y_o * (ca * si)
    return (x, y, z)


def _normalize(v):
    n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if n == 0:
        return v
    return (v[0] / n, v[1] / n, v[2] / n)


def _cross(u, v):
    return (
        u[1] * v[2] - u[2] * v[1],
        u[2] * v[0] - u[0] * v[2],
        u[0] * v[1] - u[1] * v[0],
    )


def _dot(u, v):
    return u[0] * v[0] + u[1] * v[1] + u[2] * v[2]


def _dist2(a, b):
    dx, dy, dz = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return dx * dx + dy * dy + dz * dz


def min_orbit_distance_km(orbit_a, orbit_b, cancel_event):
    """
    Minimum distance (km) between the two orbit *curves*, independent of
    where each body currently sits in its orbit. Returns None if cancelled.
    """

    def point(orbit, mean_anomaly):
        return orbital_state_vector(
            orbit["a"], orbit["e"], orbit["argp"],
            orbit["inc"], orbit["node"], mean_anomaly,
        )

    step_deg = 360.0 / ORBIT_COARSE_SAMPLES
    pos_a = [point(orbit_a, i * step_deg) for i in range(ORBIT_COARSE_SAMPLES)]
    pos_b = [point(orbit_b, j * step_deg) for j in range(ORBIT_COARSE_SAMPLES)]

    heap = []
    for i, pa in enumerate(pos_a):
        if cancel_event.is_set():
            return None
        for j, pb in enumerate(pos_b):
            d2 = _dist2(pa, pb)
            if len(heap) < ORBIT_REFINE_TOPK:
                heapq.heappush(heap, (-d2, i, j))
            elif -d2 > heap[0][0]:
                heapq.heapreplace(heap, (-d2, i, j))

    seeds = [(i, j) for (_, i, j) in heap]

    # Line-of-nodes seeding: near-coplanar, closely-nested orbits approach
    # only in a sliver around their mutual node that the coarse grid alone
    # can miss.
    quarter = ORBIT_COARSE_SAMPLES // 4
    normal_a = _normalize(_cross(pos_a[0], pos_a[quarter]))
    normal_b = _normalize(_cross(pos_b[0], pos_b[quarter]))
    node_line = _cross(normal_a, normal_b)
    node_line_len = math.sqrt(_dot(node_line, node_line))
    if node_line_len > 1e-9:
        node_line = _normalize(node_line)
        norm_a_units = [_normalize(p) for p in pos_a]
        norm_b_units = [_normalize(p) for p in pos_b]
        for direction in (node_line, tuple(-c for c in node_line)):
            best_i = max(range(ORBIT_COARSE_SAMPLES), key=lambda i: _dot(norm_a_units[i], direction))
            best_j = max(range(ORBIT_COARSE_SAMPLES), key=lambda j: _dot(norm_b_units[j], direction))
            seeds.append((best_i, best_j))

    best_overall = math.inf
    for (i0, j0) in seeds:
        if cancel_event.is_set():
            return None
        ma, mb = i0 * step_deg, j0 * step_deg
        step = step_deg
        for _pass in range(ORBIT_REFINE_ITERATIONS):
            local_best = math.inf
            local_ma, local_mb = ma, mb
            for di in range(-ORBIT_REFINE_GRID, ORBIT_REFINE_GRID + 1):
                cand_ma = ma + di * step
                pa = point(orbit_a, cand_ma)
                for dj in range(-ORBIT_REFINE_GRID, ORBIT_REFINE_GRID + 1):
                    cand_mb = mb + dj * step
                    d2 = _dist2(pa, point(orbit_b, cand_mb))
                    if d2 < local_best:
                        local_best, local_ma, local_mb = d2, cand_ma, cand_mb
            ma, mb = local_ma, local_mb
            step /= 2.0
            if local_best < best_overall:
                best_overall = local_best

    return math.sqrt(best_overall)


def _position(chain, t_ms):
    """Sum of the orbits in a chain: a binary member is its own orbit plus its
    barycentre's. An empty chain is the stationary centre."""
    x = y = z = 0.0
    for orbit in chain:
        days_elapsed = (t_ms - orbit["epoch_ms"]) / DAY_MS
        p = orbital_state_vector(
            orbit["a"], orbit["e"], orbit["argp"], orbit["inc"], orbit["node"],
            orbit["mean_anomaly0"] + (days_elapsed / orbit["period"]) * 360.0,
        )
        x, y, z = x + p[0], y + p[1], z + p[2]
    return (x, y, z)


def _max_speed(orbit):
    """Periapsis speed in km/ms."""
    e = _clamp_eccentricity(orbit["e"])
    return (
        2 * math.pi * orbit["a"] * AU_KM / (orbit["period"] * DAY_MS)
        * math.sqrt((1 + e) / (1 - e))
    )


def _bisect(gap, outside, inside):
    for _ in range(BISECT_ITERATIONS):
        mid = (outside + inside) / 2.0
        if gap(mid) <= 0:
            inside = mid
        else:
            outside = mid
    return inside


def next_contact(chain_a, chain_b, band, now_ms, horizon_ms, edge_bound_ms, cancel_event):
    """
    The first contact window {start_ms, end_ms} where the centre separation
    falls within band (min_km, max_km). Returns None if there is none before the
    horizon or the search was cancelled.

    The separation can't change faster than the sum of the orbital speeds, so
    the search safely skips ahead by however long closing the gap would take.
    """
    min_km, max_km = band
    speed = sum(_max_speed(o) for o in chain_a + chain_b)

    def gap(t_ms):
        sep = math.sqrt(_dist2(_position(chain_a, t_ms), _position(chain_b, t_ms)))
        return max(sep - max_km, min_km - sep)

    def edge(t_ms, direction):
        # walk away from a time in contact until out of it, then bisect
        inside = t_ms
        while abs(inside - t_ms) < edge_bound_ms:
            if cancel_event.is_set():
                return inside
            outside = inside + direction * MIN_STEP_MS
            if gap(outside) > 0:
                return _bisect(gap, outside, inside)
            inside = outside
        return inside

    t, previous = now_ms, None
    for _ in range(MAX_EVALUATIONS):
        if cancel_event.is_set() or t > now_ms + horizon_ms:
            return None
        g = gap(t)
        if g <= 0:
            start_ms = edge(t, -1) if previous is None else _bisect(gap, previous, t)
            return {"start_ms": start_ms, "end_ms": edge(t, 1)}
        previous = t
        t += max(g / speed, MIN_STEP_MS)

    return None


_TS_RE = re.compile(r"([+-]\d{2}):?(\d{2})?$")


def _parse_epoch_ms(ts):
    if not ts:
        return None
    s = str(ts).strip().replace("T", " ")
    if s.endswith("Z"):
        s = s[:-1]
        try:
            dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            return dt.timestamp() * 1000.0
        except ValueError:
            return None

    m = _TS_RE.search(s)
    if m:
        minutes = m.group(2) or "00"
        s = s[: m.start()] + m.group(1) + minutes
        try:
            dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S%z")
            return dt.timestamp() * 1000.0
        except ValueError:
            return None

    try:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return dt.timestamp() * 1000.0
    except ValueError:
        return None


def _radius_km(body):
    if body.get("type") == "Star":
        solar_radius = body.get("solarRadius")
        if solar_radius is None:
            return None
        return solar_radius * 695500.0
    return body.get("radius")


def _build_orbit(body):
    if body.get("type") not in ("Planet", "Star", "Barycentre"):
        return None

    a = body.get("semiMajorAxis")
    e = body.get("orbitalEccentricity")
    period = body.get("orbitalPeriod")
    inc = body.get("orbitalInclination")
    argp = body.get("argOfPeriapsis")
    node = body.get("ascendingNode")
    mean_anomaly = body.get("meanAnomaly")

    if None in (a, e, period, inc, argp, node, mean_anomaly):
        return None
    if a <= 0 or e < 0 or e >= 1 or period <= 0:
        return None

    # Spansh records when the mean anomaly was measured, which can be older
    # than the body's last update
    timestamps = body.get("timestamps") or {}
    epoch_ms = _parse_epoch_ms(timestamps.get("meanAnomaly") or body.get("updateTime"))
    if epoch_ms is None:
        return None

    return {
        "a": a,
        "e": e,
        "inc": inc,
        "argp": argp,
        "node": node,
        "period": period,
        "mean_anomaly0": mean_anomaly,
        "epoch_ms": epoch_ms,
    }


def scan_signature(bodies):
    """Changes whenever there is something new to calculate."""
    return frozenset(
        body_id for body_id, body in bodies.items() if _build_orbit(body)
    )


def _parent_ids(bodies):
    """bodyId -> id of what it orbits. Barycentres don't say, so theirs comes
    from the parents list of anything orbiting inside them."""
    parent_ids = {}
    for body_id, body in bodies.items():
        chain = body.get("parents") or []
        ids = [list(parent.values())[0] for parent in chain]
        if ids:
            parent_ids[body_id] = ids[0]
        for i in range(len(chain) - 1):
            if "Null" in chain[i]:
                parent_ids.setdefault(ids[i], ids[i + 1])
    return parent_ids


def _shapes(body):
    """The solid body and each of its rings, as radial extents in km."""
    shapes = []
    radius = _radius_km(body)
    if radius:
        shapes.append({"ring": False, "inner": 0.0, "outer": radius})
    for ring in body.get("rings") or []:
        inner, outer = ring.get("innerRadius"), ring.get("outerRadius")
        if "Belt" in ring.get("name", "") or not inner or not outer:
            continue
        # ring radii are in metres
        shapes.append({"ring": True, "inner": inner / 1000.0, "outer": outer / 1000.0})
    return shapes


def contact_band(a, b):
    """(min_km, max_km) of centre separation at which two shapes overlap. Rings
    have a hole, so can be too close to touch."""
    edge = (a["ring"] + b["ring"]) * RING_THICKNESS_KM / 2.0
    if a["ring"] and b["ring"]:
        min_km = a["inner"] + b["inner"]
    else:
        min_km = max(a["inner"] - b["outer"], b["inner"] - a["outer"])
    return (max(0.0, min_km - edge), a["outer"] + b["outer"] + edge)


class _System:
    def __init__(self, bodies, cancel_event):
        self.cancel_event = cancel_event
        self.parent_ids = _parent_ids(bodies)
        self.orbits = {}
        self.shapes = {}
        self.barycentres = set()
        self.orbit_distances = {}
        for body_id, body in bodies.items():
            orbit = _build_orbit(body)
            if orbit:
                self.orbits[body_id] = orbit
            if body.get("type") in ("Planet", "Star"):
                shapes = _shapes(body)
                if shapes:
                    self.shapes[body_id] = shapes
        # a barycentre we haven't scanned is still known from its members
        for body in bodies.values():
            for parent in body.get("parents") or []:
                if "Null" in parent:
                    self.barycentres.add(parent["Null"])

    def reach_km(self, body_id):
        """How far a body or binary extends from the point following its orbit."""
        if body_id not in self.barycentres:
            return max((s["outer"] for s in self.shapes.get(body_id, [])), default=0.0)
        reach = 0.0
        for member, parent in self.parent_ids.items():
            if parent == body_id and member in self.orbits:
                orbit = self.orbits[member]
                swing = orbit["a"] * (1 + orbit["e"]) * AU_KM
                reach = max(reach, swing + self.reach_km(member))
        return reach

    def orbits_in_reach(self, id_a, id_b, contact_km):
        """Whether two orbits around the same point pass within contact_km."""
        a, b = self.orbits.get(id_a), self.orbits.get(id_b)
        if not a or not b:
            return False
        peri_a, apo_a = a["a"] * (1 - a["e"]), a["a"] * (1 + a["e"])
        peri_b, apo_b = b["a"] * (1 - b["e"]), b["a"] * (1 + b["e"])
        if (max(peri_a, peri_b) - min(apo_a, apo_b)) * AU_KM > contact_km:
            return False

        key = (id_a, id_b)
        if key not in self.orbit_distances:
            self.orbit_distances[key] = min_orbit_distance_km(a, b, self.cancel_event)
        distance = self.orbit_distances[key]
        return distance is not None and distance <= contact_km

    def resolve(self, id_a, id_b):
        """
        How to time a pair of bodies: (chain_a, chain_b, carriers), where
        carriers are the ids of the two orbits around a common point that bring
        the pair together, or None when one body orbits the other. Returns None
        for pairs that can't be predicted.
        """
        parent_a, parent_b = self.parent_ids.get(id_a), self.parent_ids.get(id_b)

        if parent_a == id_b:
            return ([self.orbits[id_a]], [], None) if id_a in self.orbits else None
        if parent_b == id_a:
            return ([], [self.orbits[id_b]], None) if id_b in self.orbits else None

        # each body as itself, or stepped up to its barycentre if it's in a binary
        binary_a = parent_a if parent_a in self.barycentres else None
        binary_b = parent_b if parent_b in self.barycentres else None
        for carrier_a, carrier_b in (
            (id_a, id_b),
            (binary_a, id_b),
            (id_a, binary_b),
            (binary_a, binary_b),
        ):
            if carrier_a is None or carrier_b is None or carrier_a == carrier_b:
                continue
            shared = self.parent_ids.get(carrier_a)
            if shared is None or shared != self.parent_ids.get(carrier_b):
                continue
            chain_a = list(dict.fromkeys((id_a, carrier_a)))
            chain_b = list(dict.fromkeys((id_b, carrier_b)))
            if not all(i in self.orbits for i in chain_a + chain_b):
                return None
            return (
                [self.orbits[i] for i in chain_a],
                [self.orbits[i] for i in chain_b],
                (carrier_a, carrier_b),
            )
        return None

    def pair_contacts(self, id_a, id_b, now_ms, ringed=()):
        """
        The body contact and the ring contact of a pair, whichever it has.
        ringed holds the bodies already known to have a ring contact.
        """
        resolved = self.resolve(id_a, id_b)
        if not resolved:
            return []
        chain_a, chain_b, carriers = resolved
        nested = len(chain_a) > 1 or len(chain_b) > 1
        periods = [orbit["period"] for orbit in chain_a + chain_b]
        locked = (
            carriers is not None
            and not nested
            and abs(periods[0] - periods[1]) < 1e-6
        )

        if nested:
            horizon = min(MAX_SLOW_PERIODS * max(periods), MAX_FAST_PERIODS * min(periods))
        elif carriers is None or locked:
            horizon = periods[0]  # repeats exactly every orbit
        else:
            horizon = MAX_CONJUNCTIONS / abs(1.0 / periods[0] - 1.0 / periods[1])
        horizon = min(horizon, MAX_SEARCH_DAYS)

        found = {}
        for shape_a in self.shapes[id_a]:
            for shape_b in self.shapes[id_b]:
                if self.cancel_event.is_set():
                    return []
                ring = shape_a["ring"] or shape_b["ring"]
                # one ring contact is enough to flag both bodies
                if ring and (ring in found or (id_a in ringed and id_b in ringed)):
                    continue
                # one body orbiting another isn't a collision candidate, and
                # equal periods (Trojans/rosettes) never lap each other
                if not ring and (carriers is None or locked):
                    continue
                # rings between members of two binaries aren't predicted
                if ring and len(chain_a) > 1 and len(chain_b) > 1:
                    continue

                band = contact_band(shape_a, shape_b)
                if nested:
                    # is it worth searching these two branches at all?
                    reach = self.reach_km(carriers[0]) + self.reach_km(carriers[1])
                    if not self.orbits_in_reach(carriers[0], carriers[1], reach):
                        continue
                elif carriers and not locked:
                    if not self.orbits_in_reach(id_a, id_b, band[1]):
                        continue

                contact = next_contact(
                    chain_a, chain_b, band, now_ms, horizon * DAY_MS,
                    min(periods) * DAY_MS, self.cancel_event,
                )
                if contact:
                    found[ring] = dict(contact, ring=ring)

        return list(found.values())


def compute_system_collisions(bodies, now_ms, cancel_event):
    """
    bodies: dict of bodyId -> body dict (same shape as CodexTypes.bodies).
    Returns dict of bodyId -> [{start_ms, end_ms, ring, partner_id}, ...], or
    None if cancelled before completion.
    """
    system = _System(bodies, cancel_event)
    ids = list(system.shapes)

    results = {}
    ringed = set()
    for index, id_a in enumerate(ids):
        for id_b in ids[index + 1:]:
            contacts = system.pair_contacts(id_a, id_b, now_ms, ringed)
            if cancel_event.is_set():
                return None
            for contact in contacts:
                if contact["ring"]:
                    ringed.update((id_a, id_b))
                results.setdefault(id_a, []).append(dict(contact, partner_id=id_b))
                results.setdefault(id_b, []).append(dict(contact, partner_id=id_a))

    return results


class CollisionCalculator(threading.Thread):
    """Background thread wrapper, matching the codexName/poiTypes pattern
    already used elsewhere in codex.py. Cancel via the shared cancel_event
    (e.g. on system change or plugin shutdown) - the searches check it
    frequently and bail out promptly."""

    def __init__(self, bodies, cancel_event, callback):
        threading.Thread.__init__(self, daemon=True)
        self.bodies = bodies
        self.cancel_event = cancel_event
        self.callback = callback

    def run(self):
        now_ms = time.time() * 1000.0
        try:
            results = compute_system_collisions(self.bodies, now_ms, self.cancel_event)
        except Exception as e:
            Debug.logger.error("Error computing collision predictions")
            Debug.logger.exception(e)
            results = None

        if not self.cancel_event.is_set():
            self.callback(results)
