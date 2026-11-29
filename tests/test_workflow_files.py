import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow_files import (  # noqa: E402
    WorkflowError,
    list_workflow_files,
    parse_workflow,
    read_workflow_json,
    workflow_roots,
)


def write_json(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class WorkflowRootTests(unittest.TestCase):
    def test_only_existing_directories_are_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp)
            (user_dir / "default" / "workflows").mkdir(parents=True)
            module = types.SimpleNamespace(get_user_directory=lambda: str(user_dir))
            roots = workflow_roots(module)
            self.assertEqual(roots, [(user_dir / "default" / "workflows").resolve()])

    def test_missing_user_directory_returns_empty(self):
        module = types.SimpleNamespace(get_user_directory=lambda: "")
        self.assertEqual(workflow_roots(module), [])


class WorkflowListTests(unittest.TestCase):
    def test_sorted_by_modified_and_hidden_dirs_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            older = write_json(root / "a.json", "{}")
            newer = write_json(root / "子目录" / "b.JSON", "{}")
            write_json(root / ".cache" / "c.json", "{}")
            write_json(root / "__pycache__" / "d.json", "{}")
            import os

            os.utime(older, (1000, 1000))
            os.utime(newer, (2000, 2000))
            items = list_workflow_files([root])
            names = [item["name"] for item in items]
            self.assertEqual(names, ["b.JSON", "a.json"])
            self.assertEqual(items[0]["rel"], "子目录/b.JSON")

    def test_oversized_file_is_not_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big = root / "big.json"
            big.write_bytes(b"{" + b"a" * (40 * 1024 * 1024) + b"}")
            write_json(root / "small.json", "{}")
            names = [item["name"] for item in list_workflow_files([root])]
            self.assertEqual(names, ["small.json"])


class ParseWorkflowTests(unittest.TestCase):
    def test_ui_format_keeps_custom_package_and_drops_core(self):
        payload = {
            "nodes": [
                {"id": 1, "type": "KSampler", "properties": {"cnr_id": "comfy-core"}},
                {"id": 2, "type": "ComfyMath_Add", "properties": {"cnr_id": "evanspearman/ComfyMath"}},
                {"id": 3, "type": "Note"},
            ]
        }
        parsed = parse_workflow(payload)
        self.assertEqual(parsed["format"], "ui")
        self.assertEqual(parsed["node_count"], 3)
        self.assertEqual(
            [node["type"] for node in parsed["nodes"]],
            ["KSampler", "ComfyMath_Add", "Note"],
        )
        self.assertEqual(parsed["nodes"][1]["package_id"], "evanspearman/ComfyMath")
        self.assertNotIn("package_id", parsed["nodes"][0])

    def test_api_format_uses_class_type(self):
        payload = {"1": {"class_type": "KSampler", "inputs": {}}, "2": {"class_type": "CLIPTextEncode"}}
        parsed = parse_workflow(payload)
        self.assertEqual(parsed["format"], "api")
        self.assertEqual(parsed["types"], ["CLIPTextEncode", "KSampler"])
        self.assertEqual(parsed["node_count"], 2)

    def test_subgraphs_and_group_nodes_are_local_types(self):
        payload = {
            "nodes": [{"id": 1, "type": "sub-1"}],
            "definitions": {
                "subgraphs": [
                    {"id": "sub-1", "nodes": [{"id": 9, "type": "ComfyMath_Add"}]},
                ]
            },
            "extra": {
                "groupNodes": {
                    "我的组": {"nodes": [{"id": 7, "type": "KSampler"}]},
                }
            },
        }
        parsed = parse_workflow(payload)
        self.assertEqual(sorted(parsed["local_types"]), ["sub-1", "我的组"])
        types = parsed["types"]
        self.assertIn("ComfyMath_Add", types)
        self.assertIn("sub-1", types)

    def test_invalid_payloads_raise_readable_errors(self):
        with self.assertRaises(WorkflowError):
            parse_workflow([])
        with self.assertRaises(WorkflowError):
            parse_workflow({"foo": 1})
        with self.assertRaises(WorkflowError):
            parse_workflow({"nodes": [{"id": 1}]})


class ReadWorkflowTests(unittest.TestCase):
    def test_reads_utf8_with_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            path.write_text('\ufeff{"nodes": []}', encoding="utf-8")
            self.assertEqual(read_workflow_json(path), {"nodes": []})

    def test_rejects_non_json_and_broken_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "w.txt"
            txt.write_text("{}", encoding="utf-8")
            with self.assertRaises(WorkflowError):
                read_workflow_json(txt)
            broken = Path(tmp) / "broken.json"
            broken.write_text("{oops", encoding="utf-8")
            with self.assertRaises(WorkflowError) as ctx:
                read_workflow_json(broken)
            self.assertIn("JSON", str(ctx.exception))

    def test_missing_file_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(WorkflowError):
                read_workflow_json(Path(tmp) / "nope.json")


if __name__ == "__main__":
    unittest.main()
