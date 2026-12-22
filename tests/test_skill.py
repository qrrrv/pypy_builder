"""Exercise standalone exports with no access to the user's builder or signing profile."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import pypy_build as builder
import pypy_skill as skill


class SkillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.zip = skill.export("zip", builder.TOOL_VERSION)
        with zipfile.ZipFile(io.BytesIO(self.zip)) as bundle:
            self.assertIsNone(bundle.testzip())
            bundle.extractall(self.work)
        self.folder = self.work / "pypy-builder"
        self.helper = self.folder / "scripts/module.py"
        self.engine = self.folder / "assets/builder/pypy_build.py"

    def invoke(self, script, *args, success=True):
        env = dict(os.environ, PYPY_CONFIG=str(self.work / "config.json"), PYTHONDONTWRITEBYTECODE="1")
        env.pop("PYPY_BUILDER_PATH", None)
        if script == self.helper:
            env["PYPY_SIGN_KEY"] = str(self.work / "absent-signing-key")
        result = subprocess.run([sys.executable, "-B", str(script), *map(str, args)], cwd=self.work,
                                env=env, stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=150)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result.stdout

    def test_examples(self):
        catalog = json.loads((self.folder / "scripts/catalog.json").read_bytes())
        summary = self.invoke(self.helper, "list")
        for key in catalog:
            with self.subTest(template=key):
                self.assertIn(key, summary)
                target = self.work / ("Мой проект " + key)
                self.invoke(self.helper, "new", key, target, "--developer", "@demo")
                self.assertIn("@demo", (target / ("pypy.toml" if key == "standalone" else "main.py")).read_text())
                out = self.work / (key + ".pypy")
                text = self.invoke(self.helper, "check", target, "--run", "--out", out)
                report = json.loads(text.splitlines()[-1])
                self.assertEqual(report["scenario"], "passed")
                self.assertEqual(report["builder"], builder.TOOL_VERSION)
                self.assertEqual(report["sha256"], hashlib.sha256(out.read_bytes()).hexdigest())
                self.assertFalse(any(n.startswith("tests/") for n in report["files"]))
                self.assertEqual(builder.inspect_archive(str(out))["signature"]["status"], "unsigned")
                if key == "gallery":
                    with zipfile.ZipFile(out) as product:
                        self.assertEqual(product.read("assets/cover.png"), (target / "assets/cover.png").read_bytes())

    def test_portable_formats(self):
        for fmt in skill.FORMATS:
            out = self.work / ("product." + fmt)
            self.invoke(self.engine, "skill", "--format", fmt, "-o", out)
            self.assertEqual(out.read_bytes(), skill.export(fmt, builder.TOOL_VERSION))
            self.invoke(self.engine, "skill", "-o", out, success=False)
        doc = (self.work / "product.md").read_text()
        anchors = re.findall(r'<a id="([^"]+)"></a>', doc)
        self.assertEqual(len(set(anchors)), len(anchors))
        for link in re.findall(r"\]\(([^)]+)\)", doc):
            if link.startswith("#"):
                self.assertIn(link[1:], anchors)
            else:
                self.assertTrue(link.startswith("https://"), link)
        for snippet in re.findall(r"^```python\n(.*?)^```$", doc, re.S | re.M):
            compile(snippet, "reference", "exec")
        for snippet in re.findall(r"^```json\n(.*?)^```$", doc, re.S | re.M):
            json.loads(snippet)
        with zipfile.ZipFile(self.work / "product.skill") as lean:
            self.assertIn("pypy-builder/SKILL.md", lean.namelist())
            self.assertNotIn("pypy-builder/assets/builder/pypy_build.py", lean.namelist())
            self.assertIn("pypy-builder/scripts/module.py", lean.namelist())
            self.assertNotIn(b"developer-secret", lean.read("pypy-builder/SKILL.md"))

    def test_only_listed_files(self):
        secret = self.folder / "assets/examples/tasks/private.txt"
        secret.write_text("developer-secret")
        root = self.engine.parent
        for fmt in skill.FORMATS:
            self.assertEqual(skill.export(fmt, builder.TOOL_VERSION, root), skill.export(fmt, builder.TOOL_VERSION))
        entry = self.folder / "assets/examples/tasks/main.py"
        entry.unlink()
        entry.symlink_to(secret)
        with self.assertRaises(ValueError):
            skill.export("zip", builder.TOOL_VERSION, root)

    def test_failure_does_not_replace_artifact_or_source(self):
        project = self.work / "test"
        out = self.work / "test.pypy"
        self.invoke(self.helper, "new", "reply", project)
        self.invoke(self.helper, "new", "reply", project, success=False)
        scenario = project / "tests/demo.json"
        scenario.write_text('[{"send":".wordlens test","expect":"impossible!"}]')
        self.invoke(self.helper, "check", project, "--run", "-o", out, success=False)
        self.assertFalse(out.exists())
        static = self.invoke(self.helper, "check", project, "-o", out)
        self.assertEqual(json.loads(static.splitlines()[-1])["scenario"], "not_run")
        previous = out.read_bytes()
        self.invoke(self.helper, "check", project, "-o", out, success=False)
        self.assertEqual(out.read_bytes(), previous)
        self.invoke(self.helper, "check", project, "-o", project / "bad.pypy", success=False)
        self.assertFalse((project / "bad.pypy").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
