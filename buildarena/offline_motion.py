"""Single-axis fixed-base dynamics for the two probed CogMotorControllerHinge prefabs."""
from dataclasses import dataclass, field
import math
import numpy as np
import trimesh


def flag(data, key, default):
    value = str(data.get(key, default)).lower()
    if value not in ("true", "false"):
        raise ValueError(f"Invalid {key}: {value}")
    return value == "true"


@dataclass
class Rotor:
    index: int
    group: list
    axis: np.ndarray
    pivot: np.ndarray
    inertia: float
    moving_mass: float
    mass_offset: np.ndarray
    speed: float
    acceleration: float
    smooth: float
    automatic: bool
    brake: bool
    toggle: bool
    channels: dict = field(default_factory=dict)
    toggle_direction: float = 0.
    previous_input: float = 0.
    cap: float = 0.
    target: float = 0.
    omega: float = 0.
    alpha: float = 0.
    angle: float = 0.
    torque: float = 0.

    def command(self, channel, value):
        if self.toggle and value and not self.channels.get(channel, 0):
            direction = 1. if channel == "ForwardKey" else -1.
            self.toggle_direction = 0. if self.toggle_direction == direction else direction
        self.channels[channel] = value

    def pose(self, angle):
        return trimesh.transformations.rotation_matrix(angle, self.axis, self.pivot)

    def advance(self, dt, gravity):
        direction = self.channels.get("ForwardKey", 0.) - self.channels.get("BackwardKey", 0.)
        if self.toggle:
            direction = self.toggle_direction
        if self.automatic:
            direction = 1.
        # CombinedAcceleration(), game v1 controller. Infinite drive cap is legitimate.
        desired = math.radians(7.5 * 80.) * direction * self.speed
        blend = dt * self.smooth * min(self.acceleration / 200., 1.)
        self.target += (desired - self.target) * blend
        if direction != self.previous_input:
            self.cap = max(.001, self.acceleration * 10.) if direction else (math.inf if self.brake else 0.)
        elif direction and self.cap < math.inf:
            self.cap *= 1. + 100. * dt
            if self.cap > 1e6:
                self.cap = math.inf
        self.previous_input = direction
        rot = self.pose(self.angle)[:3, :3]
        external = np.dot(self.axis, np.cross(rot @ self.mass_offset, [0., -gravity, 0.]))
        required = self.inertia * (self.target - self.omega) / dt - external
        cap = math.inf if self.brake and not direction else self.cap
        self.torque = float(np.clip(required, -cap, cap))
        new_speed = np.clip(self.omega + dt * (self.torque + external) / self.inertia, -50., 50.)
        self.alpha = (new_speed - self.omega) / dt
        self.omega = float(new_speed)
        self.angle += self.omega * dt

    def record(self):
        center = self.pivot + self.pose(self.angle)[:3, :3] @ self.mass_offset / self.moving_mass
        return dict(angle_deg=math.degrees(self.angle), speed_deg_s=math.degrees(self.omega),
                    motor_torque=self.torque, moving_center_xyz=center.tolist())


def make_rotors(model, cuts):
    rotors = []
    mounts = {}
    for eid, (a, b) in cuts.interval.items():
        edge = model.joints[eid]
        if cuts.order[a] == edge.owner and a < len(cuts.components[0]):
            mounts[edge.owner] = (edge, a, b)
    for index, body in enumerate(model.bodies):
        if body.name not in ("Wheel", "SpinningBlock"):
            continue
        if index not in mounts or int(body.data.get("bmt-version", 1)) != 1:
            model.notes.append(f"{index}: unresolved motor mount or unsupported controller version")
            continue
        edge, a, b = mounts[index]
        group = cuts.order[a:b]
        axis = body.axis * (-1 if flag(body.data, "flipped", False) else 1)
        inertia = 0.
        mass_offset = np.zeros(3)
        for i in group:
            part = model.bodies[i]
            offset = part.center - edge.anchor
            radius = np.cross(axis, offset)
            inertia += axis @ part.inertia @ axis + part.mass * (radius @ radius)
            mass_offset += part.mass * offset
        if inertia <= 1e-10:
            model.notes.append(f"{index}: missing rotor inertia")
            continue
        speed = float(body.data.get("bmt-speed", 1.))
        acc = float(body.data.get("bmt-acceleration", math.inf))
        if not math.isfinite(speed) or math.isnan(acc):
            raise ValueError(f"Invalid motor slider at block {index}")
        # Negative acceleration is a sentinel for unlimited drive in the probed IL.
        acc = math.inf if acc < 0 else max(.1, acc)
        moving_mass = sum(model.bodies[i].mass for i in group)
        rotors.append(Rotor(index, group, axis, edge.anchor, inertia, moving_mass, mass_offset, speed, acc,
                            16. if body.name == "Wheel" else 12.,
                            flag(body.data, "bmt-automatic", body.name == "SpinningBlock"),
                            flag(body.data, "bmt-auto-brake", True),
                            flag(body.data, "bmt-toggle-mode", False)))
    nested = set()
    occupied = {}
    for r in rotors:
        for i in r.group:
            if i in occupied:
                nested.update((r.index, occupied[i]))
            occupied[i] = r.index
    if nested:
        model.notes.append(f"Coupled motor subtrees held at rest: {sorted(nested)}")
    return {r.index: r for r in rotors if r.index not in nested}
