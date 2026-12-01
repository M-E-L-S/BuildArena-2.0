"""Rest-pose geometry, mass properties and inferred Besiege joint sites (Unity XYZ)."""
from dataclasses import dataclass
from pathlib import Path
import tomllib
import xml.etree.ElementTree as ET

import fcl
import numpy as np
import quaternion
import trimesh

from .collider_loader import (
    _build_collider_from_dump, _is_add_point_collider, _is_joint_trigger_collider,
    _is_noise_collider, load_dump,
)
from .paths import get_block_registry_path


def vector(element, keys, default):
    values = np.asarray(default if element is None else [float(element.attrib[k]) for k in keys])
    if not np.isfinite(values).all():
        raise ValueError("Non-finite BSG transform.")
    return values


def rotation(element):
    q = vector(element, "wxyz", [1., 0., 0., 0.])
    if np.linalg.norm(q) < 1e-10:
        raise ValueError("Zero BSG quaternion.")
    return quaternion.as_rotation_matrix(np.quaternion(*q))


@dataclass
class Part:
    owner: int
    vertices: np.ndarray
    geom: object
    center: np.ndarray
    rotation: np.ndarray
    # Sphere or capsule core segment and radius for analytic support/containment.
    segment: np.ndarray | None = None
    radius: float = 0.

    @classmethod
    def from_mesh(cls, owner, mesh, collider, world, local_offset):
        center = mesh.bounds.mean(axis=0)
        linear = world[:3, :3]
        scale = np.linalg.norm(linear, axis=0)
        kind = collider["type"]
        if kind in ("sphere", "capsule") and np.allclose(scale, scale[0]):
            local = np.abs(collider["local_scale"])
            direction = int(collider.get("direction", 1))
            radial = np.delete(local, direction) if kind == "capsule" else local
            radius = float(collider["radius"] * max(radial) * scale[0])
            length = max(0., collider.get("height", 0.) * local[direction] * scale[0] - 2 * radius)
            orientation = quaternion.as_rotation_matrix(np.quaternion(*collider["local_rotation"]))
            local_center = orientation @ (np.asarray(collider.get("center", [0, 0, 0])) * collider["local_scale"])
            center = world[:3, 3] + linear @ (local_center + collider["local_position"] + local_offset)
            axis = (linear / scale) @ orientation[:, direction]
            segment = np.array([center - axis * length / 2, center + axis * length / 2])
            if length <= 1e-10:
                return cls(owner, np.array(mesh.vertices), fcl.Sphere(radius), center, np.eye(3), segment, radius)
            basis = trimesh.geometry.align_vectors([0, 0, 1], axis)[:3, :3]
            return cls(owner, np.array(mesh.vertices), fcl.Capsule(radius, length), center, basis, segment, radius)
        faces = np.column_stack((np.full(len(mesh.faces), 3), mesh.faces)).astype(np.int32)
        geom = fcl.Convex(np.asarray(mesh.vertices - center), len(faces), faces.ravel())
        return cls(owner, np.array(mesh.vertices), geom, center, np.eye(3))

    def placed(self, transform):
        rot, shift = transform[:3, :3], transform[:3, 3]
        obj = fcl.CollisionObject(self.geom, fcl.Transform(rot @ self.rotation, rot @ self.center + shift))
        if self.segment is not None:
            segment = self.segment @ rot.T + shift
            bottom = segment - [0., self.radius, 0.]
            return Placed(self.owner, bottom, segment.min(axis=0)-self.radius, segment.max(axis=0)+self.radius, obj)
        vertices = self.vertices @ rot.T + shift
        return Placed(self.owner, vertices, vertices.min(axis=0), vertices.max(axis=0), obj)


@dataclass
class Placed:
    owner: int
    vertices: np.ndarray
    low: np.ndarray
    high: np.ndarray
    obj: object
    joint_site: str | None = None


def candidate_pairs(entries, tolerance=1e-8):
    """Sweep X then reject disjoint Y/Z bounds before narrow-phase queries."""
    active = []
    for entry, kind in sorted(entries, key=lambda item: item[0].low[0]):
        active = [(p, tag) for p, tag in active if p.high[0] + tolerance >= entry.low[0]]
        for other, tag in active:
            if entry.owner == other.owner or (tag == kind and kind != "solid"):
                continue
            if np.all(entry.low[1:] <= other.high[1:] + tolerance) and np.all(other.low[1:] <= entry.high[1:] + tolerance):
                yield entry, kind, other, tag
        active.append((entry, kind))


@dataclass
class Body:
    guid: str
    name: str
    mass: float
    center: np.ndarray
    inertia: np.ndarray
    origin: np.ndarray
    axis: np.ndarray
    data: dict
    solids: list


@dataclass
class Joint:
    owner: int
    other: int
    anchor: np.ndarray
    source: str
    joint_site: str | None = None


def joint_site(collider):
    behaviours = collider.get("behaviour_types") or []
    if "TriggerSetJoint2" in behaviours:
        return "secondary"
    if "TriggerSetJoint" in behaviours:
        return "primary"
    # Older dumps may only identify the prefab GameObject.
    return {"TriggerForJoint": "primary", "TriggerForJoint2": "secondary"}.get(
        collider.get("gameobject_name")
    )


class Model:
    def __init__(self, xml, authored=()):
        with get_block_registry_path().open("rb") as stream:
            registry = tomllib.load(stream)["runtime_defs"]
        prefabs = load_dump()
        world_rot = rotation(xml.find("Global/Rotation"))
        world_pos = vector(xml.find("Global/Position"), "xyz", [0., 0., 0.])
        self.bodies, self.joints, self.notes = [], [], []
        self._mounts = {}
        self.root = None
        self.guids = {}
        self.build_ids = {}
        sites = []
        triggers_by_owner = {}
        for index, node in enumerate(xml.findall("Blocks/Block")):
            kind = int(node.attrib["id"])
            guid = node.attrib["guid"].lower()
            if guid in self.guids:
                raise ValueError(f"Duplicate block GUID {guid}")
            self.guids[guid] = index
            if kind == 0 and self.root is None:
                self.root = index
            prefab = prefabs.get(kind, {})
            name = prefab.get("name", f"block-{kind}")
            definition = registry.get(str(kind), {})
            data = {e.attrib["key"]: e.text for e in node.findall("Data/*") if "key" in e.attrib}
            scale = vector(node.find("Transform/Scale"), "xyz", [1., 1., 1.])
            if np.any(scale <= 0):
                raise ValueError(f"Nonpositive block scale at index {index}")
            rot = world_rot @ rotation(node.find("Transform/Rotation"))
            pos = world_pos + world_rot @ vector(node.find("Transform/Position"), "xyz", [0., 0., 0.])
            transform = np.eye(4)
            transform[:3, :3] = rot @ np.diag(scale)
            transform[:3, 3] = pos
            mass_value = data.get("mass", definition.get("weight")) if name == "Ballast" else definition.get("weight")
            if mass_value is None or not np.isfinite(float(mass_value)) or float(mass_value) <= 0:
                raise ValueError(f"Missing or invalid mass at index {index} ({name})")
            mass = float(mass_value)
            endpoints = {}
            for end, key in (("A", "start-position"), ("B", "end-position")):
                element = node.find(f"./Data/Vector3[@key='{key}']")
                if element is not None:
                    endpoints[end] = np.array([float(element.findtext(k)) for k in "XYZ"])
                    if not np.isfinite(endpoints[end]).all():
                        raise ValueError(f"Invalid {key} at index {index}")
            solids, meshes = [], []
            for c in prefab.get("colliders", []):
                if not c.get("enabled", True) or _is_noise_collider(collider=c):
                    continue
                target = _is_add_point_collider(collider=c)
                trigger = _is_joint_trigger_collider(collider=c)
                solid = not c.get("is_trigger", False)
                if not (solid or target or trigger):
                    continue
                mesh = _build_collider_from_dump(collider=c)
                if mesh is None:
                    self.notes.append(f"{index}: missing {c['type']} geometry ({c.get('gameobject_name')})")
                    continue
                local_offset = np.zeros(3)
                if trigger and c.get("gameobject_name") in endpoints:
                    local_offset = endpoints[c["gameobject_name"]] - np.asarray(c["local_position"])
                    mesh.apply_translation(local_offset)
                mesh.apply_transform(transform)
                if abs(mesh.volume) < 1e-12:
                    self.notes.append(f"{index}: degenerate collider")
                    continue
                part = Part.from_mesh(index, mesh, c, transform, local_offset)
                if solid:
                    solids.append(part)
                    meshes.append(mesh)
                if target or trigger:
                    placed = part.placed(np.eye(4))
                    if trigger:
                        placed.joint_site = joint_site(c)
                        triggers_by_owner.setdefault(index, []).append(placed)
                    sites.append((placed, "trigger" if trigger else "target"))
            if meshes:
                # Compute in block-relative coordinates to avoid cancellation at remote spawn points.
                combined = trimesh.util.concatenate(meshes)
                combined.apply_translation(-pos)
                center = pos + combined.center_mass
                inertia = combined.moment_inertia * (mass / combined.volume)
            else:
                center = pos.copy()
                inertia = np.zeros((3, 3))
                if len(endpoints) == 2:
                    a, b = (transform[:3, :3] @ endpoints[k] for k in ("A", "B"))
                    center += (a + b) / 2
                    span = b - a
                    inertia = mass / 12 * (np.dot(span, span) * np.eye(3) - np.outer(span, span))
                self.notes.append(f"{index}: no solid geometry; mass placed at origin or connector midpoint")
            self.bodies.append(Body(guid, name, mass, center, inertia, pos, rot[:, 2], data, solids))
        if self.root is None:
            raise ValueError("Machine needs a Starting Block.")
        for a, ka, b, kb in candidate_pairs(sites):
            if fcl.collide(a.obj, b.obj, fcl.CollisionRequest(), fcl.CollisionResult()):
                site, target = (a, b) if ka == "trigger" else (b, a)
                self.add_joint(site.owner, target.owner, (site.low + site.high) / 2,
                               "trigger/addpoint", site.joint_site)
        for owner, other, point in authored:
            index = self.guids[owner]
            matches = [site for site in triggers_by_owner.get(index, ())
                       if np.linalg.norm((site.low + site.high) / 2 - point) < 0.3]
            matched_site = matches[0].joint_site if len(matches) == 1 else None
            self.add_joint(index, self.guids[other], point, "authored", matched_site)

    def add_joint(self, owner, other, anchor, source, joint_site=None):
        # One target can expose several addpoint volumes at the same mount.
        pair = tuple(sorted((owner, other)))
        mounts = self._mounts.setdefault(pair, [])
        for mount in mounts:
            if np.linalg.norm(mount.anchor - anchor) < (0.3 if source == "authored" else 1e-4):
                if source != "authored" and (mount.owner != owner or mount.joint_site != joint_site):
                    mount.joint_site = "ambiguous"
                return
        joint = Joint(owner, other, anchor, source, joint_site)
        self.joints.append(joint)
        mounts.append(joint)


def read_model(source):
    if isinstance(source, Path) and source.suffix.lower() == ".bsg":
        return Model(ET.parse(source).getroot())
    if isinstance(source, Path):
        from .rendering.structure import machine_from_history
        source = machine_from_history(source)
    # Reuse block serialization without Machine.to_xml's spawn adjustment or reordering.
    xml = ET.Element("Machine")
    nodes = ET.SubElement(xml, "Blocks")
    authored = []
    build_ids = {}
    for block in sorted(source.blocks.values(), key=lambda b: b.name != "Starting Block"):
        nodes.append(ET.fromstring(block.to_xml_node().render()))
        build_ids[block.guid.lower()] = str(block.local_id)
        for face in (block.start_point, block.end_point):
            if face is not None:
                other = source.blocks[str(face.local_id)]
                authored.append((block.guid.lower(), other.guid.lower(), face.center.virtual.copy()))
    model = Model(xml, authored)
    model.build_ids = build_ids
    return model
