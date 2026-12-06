#!/usr/bin/env python3
"""The core's sbx-treehash and the box's sbx-install must hash a tool set identically. Run: python3 -B image/test_treehash.py"""
import importlib.machinery
import importlib.util
import os
import re
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(HERE, path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    return loader, mod


def block(path):
    with open(os.path.join(HERE, path), encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"# --- tree manifest.*?# --- end tree manifest ---\n", text, re.S)
    assert m, path
    return m.group(0)


class TreeHash(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "tools", "bash"))
        for rel, data, mode in (("tools.list", b"bash 100 work\n", 0o644), ("toollist.py", b"x=1\n", 0o644),
                                ("sbx-run", b"#!/bin/sh\n", 0o755), ("tools/bash/run", b"#!/bin/sh\n", 0o755),
                                ("tools/bash/gate", b"secret", 0o640)):
            p = os.path.join(self.root, rel)
            with open(p, "wb") as f:
                f.write(data)
            os.chmod(p, mode)
        loader, self.core = load("treehash", "sbx-treehash.py")
        loader.exec_module(self.core)

    def tearDown(self):
        self.tmp.cleanup()

    def test_both_copies_are_the_same_source(self):
        self.assertEqual(block("sbx-install.py"), block("sbx-treehash.py"))

    def test_it_sees_content_exec_bit_and_new_files_but_not_ownership_or_other_bits(self):
        base = self.core.tree_manifest(self.root)
        os.chmod(os.path.join(self.root, "tools/bash/gate"), 0o600)
        self.assertEqual(self.core.tree_manifest(self.root), base)
        with open(os.path.join(self.root, "tools/bash/run"), "ab") as f:
            f.write(b"# tampered\n")
        changed = self.core.tree_manifest(self.root)
        self.assertNotEqual(changed, base)
        os.chmod(os.path.join(self.root, "tools/bash/run"), 0o644)
        self.assertNotEqual(self.core.tree_manifest(self.root), changed)
        with open(os.path.join(self.root, "tools/bash/extra"), "wb") as f:
            f.write(b"x")
        self.assertNotEqual(self.core.tree_manifest(self.root), base)

    def test_a_symlink_is_not_followed_or_counted(self):
        base = self.core.tree_manifest(self.root)
        os.symlink("/etc/passwd", os.path.join(self.root, "tools/bash/link"))
        self.assertEqual(self.core.tree_manifest(self.root), base)

    def test_the_box_function_computes_the_same_value(self):
        ns = {"os": os}
        exec(block("sbx-install.py"), ns)
        self.assertEqual(ns["tree_manifest"](self.root), self.core.tree_manifest(self.root))


if __name__ == "__main__":
    unittest.main()
