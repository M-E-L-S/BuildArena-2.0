"""Support polygons, solid intersections and cut loads on the inferred joint graph."""
import numpy as np
import fcl

from .offline_model import candidate_pairs


def hull_xz(points):
    points = sorted(set(map(tuple, np.round(points, 10))))
    if len(points) < 3:
        return np.asarray(points)

    def half(seq):
        result = []
        for p in seq:
            while len(result) >= 2:
                a, b = result[-2:]
                if (b[0]-a[0])*(p[1]-a[1]) - (b[1]-a[1])*(p[0]-a[0]) > 1e-12:
                    break
                result.pop()
            result.append(p)
        return result
    return np.array(half(points)[:-1] + half(reversed(points))[:-1])


def stability(bodies, placed, ground):
    mass = sum(b.mass for b in bodies)
    center = sum(b.mass * b.center for b in bodies) / mass
    result = dict(mass=mass, center_of_mass_xyz=center.tolist(), ground_y=ground,
                  support_blocks=[], support_xz=[], margin=None, closest_edge_xz=None)
    points = []
    supports = set()
    for p in placed:
        if p.low[1] < ground - 1e-5:
            return dict(result, status="penetrating_ground")
        touching = p.vertices[p.vertices[:, 1] <= ground + 1e-5]
        if len(touching):
            points.extend(touching[:, [0, 2]])
            supports.add(p.owner)
    if not points:
        return dict(result, status="unsupported")
    polygon = hull_xz(points)
    result.update(support_xz=polygon.tolist(), support_blocks=sorted(supports))
    q = center[[0, 2]]
    if len(polygon) == 1:
        distance = np.linalg.norm(q - polygon[0])
        return dict(result, status="point_support", margin=-float(distance))
    end = np.roll(polygon, -1, axis=0)
    sides = end - polygon
    relative = q - polygon
    fractions = np.clip((relative * sides).sum(axis=1) / (sides * sides).sum(axis=1), 0, 1)
    distances = np.linalg.norm(relative - fractions[:, None] * sides, axis=1)
    k = int(np.argmin(distances))
    distance = float(distances[k])
    inside = np.all(sides[:, 0]*relative[:, 1] - sides[:, 1]*relative[:, 0] >= -1e-10)
    result.update(closest_edge_xz=[polygon[k].tolist(), end[k].tolist()])
    if len(polygon) == 2:
        return dict(result, status="line_support", margin=-distance)
    return dict(result, status="marginal" if distance < 1e-7 else ("stable" if inside else "tipping"),
                margin=distance if inside else -distance)


def overlaps(placed, groups=None):
    pairs = {}
    for a, _, b, _ in candidate_pairs((p, "solid") for p in placed):
        if groups is not None and groups.get(a.owner) == groups.get(b.owner):
            continue
        contact = fcl.CollisionResult()
        if fcl.collide(a.obj, b.obj, fcl.CollisionRequest(num_max_contacts=1, enable_contact=True), contact):
            depth = max((v.penetration_depth for v in contact.contacts), default=0.)
            if depth > 1e-6:
                pair = tuple(sorted((a.owner, b.owner)))
                pairs[pair] = max(pairs.get(pair, 0.), float(depth))
    return pairs


class Cuts:
    """DFS intervals of bridges in a multigraph. Traversal and storage are O(V+E)."""
    def __init__(self, model):
        adjacency = [[] for b in model.bodies]
        for eid, edge in enumerate(model.joints):
            adjacency[edge.owner].append((edge.other, eid))
            adjacency[edge.other].append((edge.owner, eid))
        self.order, self.interval, self.components = [], {}, []
        discovered = {}
        low = {}
        for root in [model.root, *range(len(adjacency))]:
            if root in discovered:
                continue
            start = len(self.order)
            discovered[root] = low[root] = start
            self.order.append(root)
            stack = [(root, -1, iter(adjacency[root]))]
            while stack:
                node, parent_edge, neighbors = stack[-1]
                edge = next(neighbors, None)
                if edge is None:
                    stack.pop()
                    if stack:
                        parent = stack[-1][0]
                        low[parent] = min(low[parent], low[node])
                        if low[node] > discovered[parent]:
                            self.interval[parent_edge] = (discovered[node], len(self.order))
                    continue
                other, eid = edge
                if eid == parent_edge:
                    continue
                if other in discovered:
                    low[node] = min(low[node], discovered[other])
                    continue
                discovered[other] = low[other] = len(self.order)
                self.order.append(other)
                stack.append((other, eid, iter(adjacency[other])))
            self.components.append(self.order[start:])


# Besiege 1.91 (Steam 25434581), physics-probe prefab-values.json.
BREAK_LIMITS = {
    "Ballast": (6187, 6187), "Log": (11000, 11000), "DoubleWoodenBlock": (5500, 5500),
    "SingleWoodenBlock": (6500, 6500), "Wheel": (55000, 55000), "WoodenPole": (5500, 5500),
    "BombHolder": (9625, 9625), "SpinningBlock": (13750, 13750), "Hinge": (18000, 18000),
    "Suspension": (15000, 15000), "Brace": (7700, 27500),
}

# Steam build 25434581, level0: TriggerSetJoint2.jointToCopy references a
# separate ConfigurableJoint. Its breakForce and breakTorque are equal on
# each of the following prefabs; primary joint values above can differ.
SECONDARY_BREAK_LIMIT = {
    "Axle": 35000, "BallJoint": 35000, "BigBarrel": 35000, "Buoyancy": 35000,
    "CogLargeUnpowered": 35000, "CogMediumPowered": 35000, "CogMediumUnpowered": 35000,
    "CornerWoodenBlock": 7000, "DoubleWoodenBlock": 35000, "FuelBarrel": 15000,
    "FuelBarrelBig": 25000, "FuelCoupler": 15000, "FuelPump": 15000, "Hinge": 35000,
    "Log": 70000, "ScalingBlock": 35000, "SingleWoodenBlock": 35000, "SteeringHinge": 35000,
    "Swivel": 35000, "WoodenPole": 35000,
}


def break_limits(prefab, site):
    if site == "secondary":
        limit = SECONDARY_BREAK_LIMIT.get(prefab)
        return (limit, limit) if limit is not None else None
    if site == "ambiguous" or (site is None and prefab in SECONDARY_BREAK_LIMIT):
        return None
    return BREAK_LIMITS.get(prefab)


class Loads:
    def __init__(self, model, cuts):
        self.cuts = cuts
        self.rows = []
        for eid, e in enumerate(model.joints):
            interval = cuts.interval.get(eid)
            limits = break_limits(model.bodies[e.owner].name, e.joint_site)
            self.rows.append(dict(blocks=[e.owner, e.other], anchor_xyz=e.anchor.tolist(), source=e.source,
                                  detached_slice=interval, joint_site=e.joint_site, break_limits=limits,
                                  status="redundant_path" if interval is None else "unknown_load",
                                  peak_force=None, peak_torque=None, peak_utilization=None))

    def resting_support(self, model, placed, ground, gravity):
        """Vertical ground reactions cancel on a free-body cut if all contacts lie on the other side."""
        support = stability(model.bodies, placed, ground)
        supported = set(support["support_blocks"])
        valid = support["status"] in ("stable", "marginal") or (
            support["status"] in ("line_support", "point_support") and abs(support["margin"]) < 1e-7
        )
        ordered = [model.bodies[i] for i in self.cuts.order]
        ref = model.bodies[model.root].origin
        weights = np.array([b.mass for b in ordered])
        first_moments = weights[:, None] * np.array([b.center-ref for b in ordered])
        prefix = np.vstack((np.zeros(5), np.cumsum(np.column_stack((
            weights, first_moments, [i in supported for i in self.cuts.order]
        )), axis=0)))
        for eid, row in enumerate(self.rows):
            interval = self.cuts.interval.get(eid)
            if len(self.cuts.components) != 1 or not valid:
                row["resting_load"] = {"status": "no_supported_equilibrium"}
            elif interval is None:
                row["resting_load"] = {"status": "redundant_path"}
            else:
                a, b = interval
                side = prefix[b] - prefix[a]
                if side[4] == len(supported):
                    side = prefix[-1] - side
                if side[4]:
                    row["resting_load"] = {"status": "ground_reaction_distribution_unknown"}
                    continue
                edge = model.joints[eid]
                arm = side[1:4] - side[0] * (edge.anchor-ref)
                force = float(side[0] * gravity)
                torque = float(gravity * np.linalg.norm(arm[[0, 2]]))
                limits = row["break_limits"]
                ratio = max(force/limits[0], torque/limits[1]) if limits else None
                row["resting_load"] = dict(force=force, torque=torque, utilization=ratio,
                                           status="unknown_threshold" if ratio is None else
                                           ("over_limit" if ratio >= 1 else "below_limit"))

    def observe(self, model, time, transforms, centers, accelerations, spin_moments, gravity):
        # Sum wrenches about a common reference, then shift each cut to its own anchor.
        origin = model.bodies[model.root].origin
        masses = np.asarray([b.mass for b in model.bodies])
        forces = masses[:, None] * (accelerations - [0., -gravity, 0.])
        moments = np.cross(centers - origin, forces) + spin_moments
        ordered = np.column_stack((forces, moments))[self.cuts.order]
        prefix = np.vstack((np.zeros(6), np.cumsum(ordered, axis=0)))
        root_size = len(self.cuts.components[0])
        for eid, (a, b) in self.cuts.interval.items():
            if a >= root_size:
                continue
            edge = model.joints[eid]
            tr = transforms[edge.owner]
            anchor = tr[:3, :3] @ edge.anchor + tr[:3, 3]
            wrench = prefix[b] - prefix[a]
            force = float(np.linalg.norm(wrench[:3]))
            torque = float(np.linalg.norm(wrench[3:] - np.cross(anchor - origin, wrench[:3])))
            row = self.rows[eid]
            if row["peak_force"] is None or force > row["peak_force"]:
                row.update(peak_force=force, peak_force_time_s=time)
            if row["peak_torque"] is None or torque > row["peak_torque"]:
                row.update(peak_torque=torque, peak_torque_time_s=time)
            if row["break_limits"] is None:
                row["status"] = "unknown_threshold"
                continue
            ratio = max(force / row["break_limits"][0], torque / row["break_limits"][1])
            if row["peak_utilization"] is None or ratio > row["peak_utilization"]:
                row.update(peak_utilization=ratio, peak_time_s=time,
                           status="over_limit" if ratio >= 1 else "below_limit")
