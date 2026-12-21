#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright(c) 2026 Intel Corporation. All rights reserved.

"""CLI, error-handling, JSON trace, and standalone runtime tests for sof-testbench4 & sof-tb-ctl."""

from __future__ import annotations

import json
import os
import pathlib
import socket
import struct
import subprocess
import tempfile
import time
import unittest


def find_bin(env_name: str, default_rel: str) -> pathlib.Path:
    if env_name in os.environ and os.environ[env_name]:
        return pathlib.Path(os.environ[env_name])
    tb_dir = pathlib.Path(__file__).resolve().parents[1]
    cand = tb_dir / "build" / default_rel
    return cand


def find_tplg_dir() -> pathlib.Path | None:
    if os.environ.get("TPLG_DIR"):
        p = pathlib.Path(os.environ["TPLG_DIR"])
        if (p / "development").is_dir():
            return p
    tb_dir = pathlib.Path(__file__).resolve().parents[1]
    for cand in (
        tb_dir.parents[1] / "sof-topologies" / "build" / "topology2",
        tb_dir.parents[1] / "sof-topology" / "build" / "topology2",
        tb_dir / "build" / "topology" / "topology2",
    ):
        if (cand / "development").is_dir():
            return cand
    return None


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestTestbenchCliAndErrors(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tb_bin = find_bin("TB_BIN", "sof-testbench4")
        cls.tb_ctl = find_bin("TB_CTL_BIN", "sof-tb-ctl")
        cls.tplg_dir = find_tplg_dir()
        if not cls.tb_bin.is_file():
            raise unittest.SkipTest(f"sof-testbench4 not found at {cls.tb_bin}")
        if not cls.tb_ctl.is_file():
            raise unittest.SkipTest(f"sof-tb-ctl not found at {cls.tb_ctl}")

    def test_help_and_version_flags(self) -> None:
        res_tb = subprocess.run([str(self.tb_bin), "-h"], capture_output=True, text=True)
        combined = res_tb.stdout + res_tb.stderr
        self.assertIn("Usage", combined)

        res_ctl = subprocess.run([str(self.tb_ctl), "-h"], capture_output=True, text=True)
        self.assertEqual(res_ctl.returncode, 0, res_ctl.stderr)
        self.assertIn("Usage", res_ctl.stdout + res_ctl.stderr)

    def test_missing_required_args_fails_cleanly(self) -> None:
        res = subprocess.run([str(self.tb_bin)], capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)

    def test_missing_topology_file_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            in_raw = pathlib.Path(tmp) / "in.raw"
            out_raw = pathlib.Path(tmp) / "out.raw"
            in_raw.write_bytes(b"\x00" * 1024)
            res = subprocess.run(
                [
                    str(self.tb_bin),
                    "-t",
                    str(pathlib.Path(tmp) / "does_not_exist.tplg"),
                    "-p",
                    "1,2",
                    "-i",
                    str(in_raw),
                    "-o",
                    str(out_raw),
                    "-b",
                    "S32_LE",
                    "-r",
                    "48000",
                    "-R",
                    "48000",
                    "-c",
                    "2",
                    "-n",
                    "2",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)

    def test_tb_ctl_connection_refused_returns_nonzero(self) -> None:
        unused_port = find_free_port()
        res = subprocess.run(
            [str(self.tb_ctl), "-H", "127.0.0.1", "-p", str(unused_port), "ping"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)

    def test_persistent_server_lifecycle_without_topologies(self) -> None:
        port = find_free_port()
        proc = subprocess.Popen(
            [str(self.tb_bin), "-I", "-S", str(port)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            ready = False
            for _ in range(40):
                ping = subprocess.run(
                    [str(self.tb_ctl), "-H", "127.0.0.1", "-p", str(port), "ping"],
                    capture_output=True,
                    text=True,
                )
                if ping.returncode == 0:
                    ready = True
                    break
                time.sleep(0.05)
            self.assertTrue(ready, "sof-testbench4 -I server failed to accept ping")

            info = subprocess.run(
                [str(self.tb_ctl), "-H", "127.0.0.1", "-p", str(port), "info"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(len(info.stdout.strip()) > 0)

            presets = subprocess.run(
                [str(self.tb_ctl), "-H", "127.0.0.1", "-p", str(port), "platform-cfg", "presets"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("ptl", presets.stdout.lower())

            subprocess.run(
                [str(self.tb_ctl), "-H", "127.0.0.1", "-p", str(port), "quit"],
                capture_output=True,
                text=True,
                check=True,
            )
            rc = proc.wait(timeout=5)
            self.assertEqual(rc, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_per_process_run_and_sched_trace_json_with_topology(self) -> None:
        if self.tplg_dir is None:
            if os.environ.get("REQUIRE_TOPOLOGIES") == "1":
                self.fail("REQUIRE_TOPOLOGIES=1 set but TPLG_DIR not found")
            self.skipTest("Compiled topology2 directory not available")

        tplg = self.tplg_dir / "development" / "sof-mtl-nocodec-dp-core-test.tplg"
        if not tplg.is_file():
            self.skipTest(f"Missing topology {tplg}")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            in_raw = tmp_path / "in.raw"
            out_files = [tmp_path / f"o{i}.raw" for i in range(1, 4)]
            json_path = tmp_path / "sched.json"

            # 0.05s stereo 48kHz S32_LE sine wave
            frames = 2400
            samples = bytearray()
            for i in range(frames):
                val = int(1000000000.0 * ((i % 48) / 48.0 - 0.5))
                samples.extend(struct.pack("<ii", val, -val))
            in_raw.write_bytes(bytes(samples))

            # Direct per-process invocation
            subprocess.run(
                [
                    str(self.tb_bin),
                    "-t",
                    str(tplg),
                    "-p",
                    "5,6,7,8,11,12",
                    "-i",
                    ",".join([str(in_raw)] * 3),
                    "-o",
                    ",".join(str(p) for p in out_files),
                    "-r",
                    "48000",
                    "-R",
                    "48000",
                    "-c",
                    "2",
                    "-n",
                    "2",
                    "-b",
                    "S32_LE",
                    "-T",
                    "10",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            for p in out_files:
                self.assertTrue(p.is_file() and p.stat().st_size > 0, f"empty output {p}")

            # Check invalid platform preset fails cleanly
            bad_res = subprocess.run(
                [
                    str(self.tb_bin),
                    "-t",
                    str(tplg),
                    "-p",
                    "5,6,7,8,11,12",
                    "-A",
                    "nonexistent_platform",
                    "-i",
                    ",".join([str(in_raw)] * 3),
                    "-o",
                    ",".join(str(p) for p in out_files),
                    "-b",
                    "S32_LE",
                    "-r",
                    "48000",
                    "-R",
                    "48000",
                    "-c",
                    "2",
                    "-n",
                    "2",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad_res.returncode, 0)

            # Verify remote sched-trace JSON export schema
            port = find_free_port()
            proc = subprocess.Popen(
                [str(self.tb_bin), "-I", "-S", str(port)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                for _ in range(40):
                    if (
                        subprocess.run(
                            [str(self.tb_ctl), "-H", "127.0.0.1", "-p", str(port), "ping"],
                            capture_output=True,
                        ).returncode
                        == 0
                    ):
                        break
                    time.sleep(0.05)
                subprocess.run(
                    [
                        str(self.tb_ctl),
                        "-H",
                        "127.0.0.1",
                        "-p",
                        str(port),
                        "run-test",
                        "-t",
                        str(tplg),
                        "-p",
                        "5,6,7,8,11,12",
                        "-i",
                        ",".join([str(in_raw)] * 3),
                        "-o",
                        ",".join(str(p) for p in out_files),
                        "-r",
                        "48000",
                        "-R",
                        "48000",
                        "-c",
                        "2",
                        "-n",
                        "2",
                        "-b",
                        "S32_LE",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                subprocess.run(
                    [
                        str(self.tb_ctl),
                        "-H",
                        "127.0.0.1",
                        "-p",
                        str(port),
                        "sched-trace",
                        "16",
                        "--json",
                        str(json_path),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                data = json.loads(json_path.read_text(encoding="utf-8"))
                self.assertIn("traceEvents", data)
                self.assertIsInstance(data["traceEvents"], list)
                self.assertGreater(len(data["traceEvents"]), 0)
            finally:
                subprocess.run(
                    [str(self.tb_ctl), "-H", "127.0.0.1", "-p", str(port), "quit"],
                    capture_output=True,
                )
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
