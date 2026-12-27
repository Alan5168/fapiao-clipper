"""Check the next release's Python support without installing project dependencies."""

import json
from pathlib import Path
import re
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[1]


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


class TestPythonSupport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        project = tomllib.loads(read("pyproject.toml"))["project"]
        cls.requires = project["requires-python"]
        cls.minimum = cls.requires.removeprefix(">=")
        prefix = "Programming Language :: Python :: "
        cls.versions = [
            item.removeprefix(prefix)
            for item in project["classifiers"]
            if item.startswith(prefix) and re.fullmatch(r"\d+\.\d+", item[len(prefix):])
        ]

    def test_release_policy(self):
        # Keep an independent floor even if every consumer changes together.
        self.assertEqual(self.requires, ">=3.11")
        self.assertEqual(self.versions, ["3.11", "3.12", "3.13", "3.14"])

    def test_ci_matrix(self):
        workflow = read(".github/workflows/ci.yml").split("\n  admission-gate:")[0]
        # The workflow uses a JSON-compatible inline list of quoted versions.
        matrices = re.findall(
            r"^      matrix:\n        python-version: (\[.*\])$", workflow, re.M
        )
        self.assertEqual(len(matrices), 1)
        self.assertEqual(json.loads(matrices[0]), self.versions)
        self.assertIn("          python-version: ${{ matrix.python-version }}\n", workflow)
        self.assertIn("          python -m pytest -v\n", workflow)

    def test_readme(self):
        readme = read("README.md")
        badges = re.findall(
            r"\[!\[Python (\d+\.\d+)\+\]\(https://img\.shields\.io/badge/"
            r"python-(\d+\.\d+)\+-blue\.svg\)\]", readme
        )
        self.assertEqual(badges, [(self.minimum, self.minimum)])
        intro = readme.split("**方式一", 1)[0]
        self.assertIn(f"下一版最低要求 Python {self.minimum}", intro)
        self.assertRegex(intro, r"Python 3\.10.*新建虚拟环境")
        self.assertIn("已发布版本的要求不变", intro)

    def test_cloud_python(self):
        base = re.findall(r"^FROM python:(\d+\.\d+)-slim$", read("Dockerfile.cloud"), re.M)
        self.assertEqual(base, ["3.12"])
        self.assertIn(base[0], self.versions)
        self.assertLessEqual(tuple(map(int, self.minimum.split("."))), (3, 12))
