"""
Locked mode activation integrity: the signed install manifest and the trusted first stage.
Nothing here runs elevated: the first-stage script runs as the current user in a temp folder.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from shutcap import elevate, manifest
from shutcap.manifest import ManifestError

PUBLIC, PRIVATE = manifest.generate_key(1024)  # small and quick: tests only


def signed(folder: Path, key=PRIVATE) -> None:
    data = manifest.make(folder, "test")
    (folder / manifest.MANIFEST).write_bytes(data)
    (folder / manifest.SIGNATURE).write_bytes(manifest.sign(data, key))


def doc(files: dict) -> bytes:
    return json.dumps({"files": files}).encode()


class TestSignature(unittest.TestCase):
    def test_round_trip(self) -> None:
        self.assertTrue(manifest.verify(b"hello", manifest.sign(b"hello", PRIVATE), PUBLIC))

    def test_changed_data_or_signature_fails(self) -> None:
        sig = manifest.sign(b"hello", PRIVATE)
        self.assertFalse(manifest.verify(b"hellp", sig, PUBLIC))
        bad = bytes([sig[0] ^ 1]) + sig[1:]
        self.assertFalse(manifest.verify(b"hello", bad, PUBLIC))
        self.assertFalse(manifest.verify(b"hello", sig[:-1], PUBLIC))

    def test_other_key_fails(self) -> None:
        _, other = manifest.generate_key(1024)
        self.assertFalse(manifest.verify(b"hello", manifest.sign(b"hello", other), PUBLIC))

    def test_no_built_in_key_verifies_nothing(self) -> None:
        self.assertFalse(manifest.verify(b"x", b"\x00" * 128, (0, 65537)))

    def test_shipped_key_is_set(self) -> None:
        n, e = manifest.PUBLIC_KEY
        self.assertEqual(e, 65537)
        self.assertGreaterEqual(n.bit_length(), 2048)


class TestManifest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "_internal").mkdir()
        (self.dir / "ShutCap.exe").write_bytes(b"app")
        (self.dir / "ShutCapService.exe").write_bytes(b"service")
        (self.dir / "_internal" / "python314.dll").write_bytes(b"dll")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_make_and_load(self) -> None:
        signed(self.dir)
        files = manifest.load(self.dir, PUBLIC, required=("ShutCap.exe", "ShutCapService.exe"))
        self.assertEqual(set(files), {"ShutCap.exe", "ShutCapService.exe", "_internal/python314.dll"})
        self.assertEqual(files["ShutCap.exe"], manifest.sha256_file(self.dir / "ShutCap.exe"))

    def test_edited_manifest_is_refused(self) -> None:
        signed(self.dir)
        path = self.dir / manifest.MANIFEST
        path.write_bytes(path.read_bytes().replace(b'"test"', b'"evil"'))
        with self.assertRaises(ManifestError):
            manifest.load(self.dir, PUBLIC)

    def test_missing_manifest_or_signature(self) -> None:
        with self.assertRaises(ManifestError):
            manifest.load(self.dir, PUBLIC)
        signed(self.dir)
        (self.dir / manifest.SIGNATURE).unlink()
        with self.assertRaises(ManifestError):
            manifest.load(self.dir, PUBLIC)

    def test_bad_paths_are_refused_even_when_signed(self) -> None:
        h = "0" * 64
        for rel in ("../evil.dll", "/abs.dll", "C:/x.dll", "a\\b.dll", "x.exe:stream", "a/./b",
                    "a//b", "trail.", "trail ", ""):
            data = doc({rel: h})
            with self.assertRaises(ManifestError, msg=rel):
                manifest.parse(data, manifest.sign(data, PRIVATE), PUBLIC)

    def test_bad_hash_duplicates_and_required(self) -> None:
        for files in ({"a.exe": "XYZ"}, {"a.exe": "A" * 64}, {"a.exe": "0" * 64, "A.EXE": "0" * 64}, {}):
            data = doc(files)
            with self.assertRaises(ManifestError, msg=files):
                manifest.parse(data, manifest.sign(data, PRIVATE), PUBLIC)
        data = doc({"a.exe": "0" * 64})
        with self.assertRaises(ManifestError):
            manifest.parse(data, manifest.sign(data, PRIVATE), PUBLIC, required=("ShutCapService.exe",))


class TestFirstStage(unittest.TestCase):
    """The PowerShell first stage, run as the current user with a temp staging parent."""

    # The test user is not an elevated admin, so let the folder's owner in too.
    SDDL = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.source = base / "app ’quote' folder"  # quotes must not break the script
        self.root = base / "programs"
        self.source.mkdir()
        self.root.mkdir()
        # A stand-in for ShutCapService.exe: a copy of cmd.exe that reports where it ran.
        shutil.copy2(Path(elevate.system_dir()) / "cmd.exe", self.source / "ShutCapService.exe")
        self.out = base / "out.txt"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_stage(self, sha: str) -> int:
        args = f'/c "echo %TMP%>"{self.out}" & cd>>"{self.out}" & exit 7"'
        script = elevate.first_stage_script(str(self.source), sha, args, "ShutCapService.exe",
                                            root=str(self.root), sddl=self.SDDL)
        ps = elevate.system_powershell()
        return subprocess.run([ps] + elevate.powershell_args(script).split(" "), timeout=60).returncode

    def test_matching_exe_runs_from_staging_with_its_own_tmp(self) -> None:
        code = self.run_stage(manifest.sha256_file(self.source / "ShutCapService.exe"))
        self.assertEqual(code, 7)
        tmp_line, cwd_line = self.out.read_text().split("\n")[:2]
        self.assertIn(str(self.root / "ShutCap.staging-"), cwd_line.strip())
        self.assertEqual(tmp_line.strip(), str(Path(cwd_line.strip()) / "tmp"))
        self.assertEqual(list(self.root.iterdir()), [])  # staging folder deleted

    def test_changed_exe_never_runs(self) -> None:
        self.assertEqual(self.run_stage("0" * 64), elevate.STAGE_TAMPERED)
        self.assertFalse(self.out.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_exe_fails(self) -> None:
        (self.source / "ShutCapService.exe").unlink()
        self.assertEqual(self.run_stage("0" * 64), elevate.STAGE_FAILED)

    def test_script_reads_program_files_from_hklm_not_the_environment(self) -> None:
        script = elevate.first_stage_script("C:\\x", "0" * 64, "", "ShutCapService.exe")
        self.assertIn("HKEY_LOCAL_MACHINE", script)
        self.assertNotIn("$env:ProgramFiles", script)
        self.assertNotIn("ProgramW6432", script)

    def test_bad_sha_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            elevate.first_stage_script("C:\\x", "zz", "", "ShutCapService.exe")


if __name__ == "__main__":
    unittest.main()
