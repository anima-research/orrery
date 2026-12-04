"""Unit tests for GLB binary parsing/bounds (meshinfo.py), Tripo option validation
matrix (tripo_options.py), and branch-tree state transitions (engine.py).

Runs cleanly under both `python3 -m unittest` (stdlib-only) and `pytest`.
"""
from __future__ import annotations

import enum
import importlib
import json
import math
import struct
import sys
import tempfile
import types
import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from app.pipeline import meshinfo


def _load_tripo_options():
    """Import app.pipeline.tripo_options, stubbing optional server deps only if absent."""
    try:
        return importlib.import_module("app.pipeline.tripo_options")
    except ModuleNotFoundError:
        # Stub minimal image_models + prompts only when pydantic_settings/sqlmodel aren't installed.
        if "app.clients" not in sys.modules:
            pkg = types.ModuleType("app.clients")
            pkg.__path__ = []
            sys.modules["app.clients"] = pkg
        if "app.clients.wavespeed" not in sys.modules:
            ws = types.ModuleType("app.clients.wavespeed")
            ws.estimate_cost = lambda *a, **k: 0.0
            sys.modules["app.clients.wavespeed"] = ws
        return importlib.import_module("app.pipeline.tripo_options")


def _load_engine_and_status():
    """Import Engine + NodeStatus, stubbing sqlmodel/config only when absent."""
    try:
        eng_mod = importlib.import_module("app.pipeline.engine")
        models_mod = importlib.import_module("app.models")
        return eng_mod.Engine, models_mod.NodeStatus
    except ModuleNotFoundError:
        class _NodeStatus(str, enum.Enum):
            pending = "pending"
            running = "running"
            completed = "completed"
            failed = "failed"
            cancelled = "cancelled"

        class _ChainStatus(str, enum.Enum):
            running = "running"
            waiting_selection = "waiting_selection"
            completed = "completed"
            failed = "failed"
            cancelled = "cancelled"

        if "sqlmodel" not in sys.modules:
            sm = types.ModuleType("sqlmodel")
            sm.select = lambda *a, **k: None
            sys.modules["sqlmodel"] = sm
        if "app.config" not in sys.modules:
            cfg = types.ModuleType("app.config")
            cfg.get_settings = lambda: None
            sys.modules["app.config"] = cfg
        if "app.db" not in sys.modules:
            db = types.ModuleType("app.db")
            db.session_scope = None
            sys.modules["app.db"] = db
        if "app.models" not in sys.modules:
            mdl = types.ModuleType("app.models")
            mdl.Asset = object
            mdl.AssetKind = object
            mdl.Chain = object
            mdl.ChainStatus = _ChainStatus
            mdl.Node = object
            mdl.NodeStatus = _NodeStatus
            mdl.OpType = object
            mdl.Project = object
            mdl.utcnow = lambda: datetime.now(timezone.utc)
            sys.modules["app.models"] = mdl
        eng_mod = importlib.import_module("app.pipeline.engine")
        return eng_mod.Engine, sys.modules["app.models"].NodeStatus


def _make_unit_cube_gltf() -> tuple[dict, bytes]:
    verts = [
        (-0.5, -0.5, -0.5), (0.5, -0.5, -0.5), (0.5, 0.5, -0.5), (-0.5, 0.5, -0.5),
        (-0.5, -0.5, 0.5), (0.5, -0.5, 0.5), (0.5, 0.5, 0.5), (-0.5, 0.5, 0.5),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
        (2, 3, 7), (2, 7, 6), (1, 2, 6), (1, 6, 5), (3, 0, 4), (3, 4, 7),
    ]
    vbytes = b"".join(struct.pack("<fff", *v) for v in verts)
    ibytes = b"".join(struct.pack("<HHH", *t) for t in tris)
    if len(ibytes) % 4:
        ibytes += b"\x00" * (4 - len(ibytes) % 4)
    blob = vbytes + ibytes
    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"name": "cube", "mesh": 0}],
        "meshes": [{
            "name": "cube_mesh",
            "primitives": [{"attributes": {"POSITION": 0}, "indices": 1}],
        }],
        "buffers": [{"byteLength": len(blob)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(vbytes)},
            {"buffer": 0, "byteOffset": len(vbytes), "byteLength": len(tris) * 6},
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": 8,
                "type": "VEC3",
                "min": [-0.5, -0.5, -0.5],
                "max": [0.5, 0.5, 0.5],
            },
            {
                "bufferView": 1,
                "componentType": 5123,
                "count": len(tris) * 3,
                "type": "SCALAR",
            },
        ],
    }
    return gltf, blob


class TestMeshinfoGlbParsingAndBounds(unittest.TestCase):
    def test_valid_glb_roundtrip_bounds_tris_and_scale(self):
        gltf, blob = _make_unit_cube_gltf()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cube.glb"
            meshinfo.write_glb(p, gltf, blob)

            parsed, out_bin = meshinfo.read_glb(p)
            self.assertEqual(parsed["asset"]["version"], "2.0")
            self.assertTrue(out_bin.startswith(blob))

            b = meshinfo.glb_bounds(p)
            self.assertIsNotNone(b)
            self.assertEqual(b["size"], [1.0, 1.0, 1.0])
            self.assertEqual(b["largest"], 1.0)
            self.assertEqual(meshinfo.glb_triangle_count(p), 12)

            scaled = Path(tmp) / "scaled.glb"
            sb = meshinfo.wrap_scale(p, scaled, 3.0)
            self.assertEqual(sb["size"], [3.0, 3.0, 3.0])

            for bad_factor in (0, -2.0, math.nan, math.inf, True):
                with self.assertRaises(ValueError):
                    meshinfo.wrap_scale(p, scaled, bad_factor)

    def test_malformed_and_truncated_glb_rejected_with_value_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = [
                ("empty", b""),
                ("short_header", b"glTF\x02\x00\x00"),
                ("bad_magic", b"NOPE" + struct.pack("<II", 2, 12)),
                ("bad_version", b"glTF" + struct.pack("<II", 1, 12)),
                ("total_lt_12", b"glTF" + struct.pack("<II", 2, 8)),
                ("total_gt_file", b"glTF" + struct.pack("<II", 2, 100)),
                ("truncated_chunk_hdr", b"glTF" + struct.pack("<II", 2, 16) + b"\x04\x00\x00\x00"),
                (
                    "truncated_chunk_body",
                    b"glTF" + struct.pack("<II", 2, 24) + struct.pack("<I4s", 16, b"JSON") + b"{}  ",
                ),
                (
                    "no_json_chunk",
                    b"glTF" + struct.pack("<II", 2, 24) + struct.pack("<I4s", 4, b"BIN\x00") + b"\x00\x00\x00\x00",
                ),
                (
                    "bad_json_syntax",
                    b"glTF" + struct.pack("<II", 2, 24) + struct.pack("<I4s", 4, b"JSON") + b"{bad",
                ),
                (
                    "non_object_json_root",
                    b"glTF" + struct.pack("<II", 2, 24) + struct.pack("<I4s", 4, b"JSON") + b"[1] ",
                ),
            ]
            for name, raw in cases:
                p = Path(tmp) / f"{name}.glb"
                p.write_bytes(raw)
                with self.subTest(case=name):
                    with self.assertRaises(ValueError):
                        meshinfo.read_glb(p)
                    self.assertIsNone(meshinfo.glb_bounds(p))
                    self.assertIsNone(meshinfo.glb_triangle_count(p))

    def test_compute_bounds_handles_cycles_and_out_of_range_indices(self):
        # Cyclic node graph + out-of-range mesh/accessor indices must not crash or recurse forever
        cyclic = {
            "scene": 0,
            "scenes": [{"nodes": [0, 99]}],
            "nodes": [
                {"children": [1], "mesh": 0},
                {"children": [0], "mesh": 42},
            ],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}, {"attributes": {"POSITION": 99}}]}],
            "accessors": [{"min": [0.0, 1.0, 2.0], "max": [2.0, 4.0, 6.0]}],
        }
        b = meshinfo.compute_bounds(cyclic)
        self.assertIsNotNone(b)
        self.assertEqual(b["size"], [2.0, 3.0, 4.0])
        self.assertEqual(b["largest"], 4.0)


class TestTripoOptionsMatrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.to = _load_tripo_options()

    def test_mesh_options_model_families_and_face_limits(self):
        to = self.to
        # P1 bounds: 50-20000
        self.assertEqual(to.clean_mesh_options({"model": "P1-20260311", "face_limit": 50})["face_limit"], 50)
        self.assertEqual(to.clean_mesh_options({"model": "P1-20260311", "face_limit": 20_000})["face_limit"], 20_000)
        for bad in (49, 20_001, True):
            with self.assertRaises(ValueError):
                to.clean_mesh_options({"model": "P1-20260311", "face_limit": bad})

        # P2 bounds: 48-50000 tri, 48-25000 quad
        self.assertEqual(to.clean_mesh_options({"model": "P2-20260801", "face_limit": 50_000})["face_limit"], 50_000)
        self.assertEqual(
            to.clean_mesh_options({"model": "P2-20260801", "quad": True, "face_limit": 25_000})["face_limit"],
            25_000,
        )
        with self.assertRaises(ValueError):
            to.clean_mesh_options({"model": "P2-20260801", "quad": True, "face_limit": 25_001})
        with self.assertRaises(ValueError):
            to.clean_mesh_options({"model": "P2-20260801", "face_limit": 47})

        # Invalid enum rejected on mesh_gen
        with self.assertRaises(ValueError):
            to.clean_mesh_options({"model": "v3.1-20260211", "texture_quality": "ultra_hd"})
        with self.assertRaises(ValueError):
            to.clean_mesh_options({"model": "v3.1-20260211", "orientation": "upside_down"})

    def test_generic_options_unknown_op_and_retopo_rig_matrix(self):
        to = self.to
        with self.assertRaises(ValueError):
            to.clean_generic_options("nonexistent_op", {})

        # Retopo v3 quad vs tri
        self.assertEqual(
            to.clean_generic_options("retopo", {"model": "v3.0", "quad": True, "face_limit": 10_000})["face_limit"],
            10_000,
        )
        with self.assertRaises(ValueError):
            to.clean_generic_options("retopo", {"model": "v3.0", "quad": True, "face_limit": 10_001})

        # Rig model resolution & retarget presets
        self.assertEqual(to.resolve_rig_model("auto", "biped", "vrm"), to.RIG_V3)
        with self.assertRaises(ValueError):
            to.resolve_rig_model(to.RIG_V25, "biped", "unity")
        self.assertEqual(
            to.resolve_retarget_animations(["preset:biped:walk", "preset:walk"], to.RIG_V25),
            ["preset:walk"],  # deduplicated after translation
        )


@dataclass
class _StubNode:
    id: str
    status: object
    updated_at: datetime
    starred: bool = False


class TestEngineBranchStateTransitions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.Engine, cls.NodeStatus = _load_engine_and_status()

    def test_first_policy_transitions(self):
        NS = self.NodeStatus
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        # Running -> wait_running
        self.assertEqual(
            self.Engine.resolve_group_selection([_StubNode("a", NS.running, t0)], "first"),
            ("wait_running", None),
        )
        # Multiple completed -> picks earliest updated_at
        nodes = [
            _StubNode("later", NS.completed, t0 + timedelta(seconds=5)),
            _StubNode("earlier", NS.completed, t0 + timedelta(seconds=1)),
            _StubNode("still_running", NS.running, t0 + timedelta(seconds=2)),
        ]
        self.assertEqual(self.Engine.resolve_group_selection(nodes, "first"), ("select", "earlier"))
        # All failed/cancelled -> fail
        dead = [_StubNode("x", NS.failed, t0), _StubNode("y", NS.cancelled, t0)]
        self.assertEqual(self.Engine.resolve_group_selection(dead, "first"), ("fail", "all candidates failed"))

    def test_starred_policy_transitions(self):
        NS = self.NodeStatus
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        # Completed without star while another still running -> wait_running
        self.assertEqual(
            self.Engine.resolve_group_selection(
                [_StubNode("a", NS.completed, t0, starred=False), _StubNode("b", NS.pending, t0)],
                "starred",
            ),
            ("wait_running", None),
        )
        # All settled, none starred -> wait_selection
        self.assertEqual(
            self.Engine.resolve_group_selection(
                [_StubNode("a", NS.completed, t0, starred=False), _StubNode("b", NS.failed, t0)],
                "starred",
            ),
            ("wait_selection", None),
        )
        # One starred -> select winner even if siblings still active
        self.assertEqual(
            self.Engine.resolve_group_selection(
                [_StubNode("a", NS.running, t0), _StubNode("b", NS.completed, t0, starred=True)],
                "starred",
            ),
            ("select", "b"),
        )
        # All failed -> fail
        self.assertEqual(
            self.Engine.resolve_group_selection([_StubNode("a", NS.failed, t0)], "starred"),
            ("fail", "all candidates failed"),
        )

    def test_safe_name_rejects_null_bytes_and_traversal(self):
        sn = self.Engine.safe_name
        self.assertEqual(sn("foo\x00.png", "ref.png"), "ref.png")
        self.assertEqual(sn("../../etc/passwd", "ref.png"), "passwd")
        self.assertEqual(sn(".hidden", "ref.png"), "ref.png")


if __name__ == "__main__":
    unittest.main()
