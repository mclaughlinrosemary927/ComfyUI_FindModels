import sys
import types
import unittest
from pathlib import Path


class Routes:
    def post(self, path):
        return lambda function: function

    def get(self, path):
        return lambda function: function


server = types.ModuleType("server")
server.PromptServer = types.SimpleNamespace(instance=types.SimpleNamespace(routes=Routes()))
folder_paths = types.ModuleType("folder_paths")
folder_paths.get_filename_list = lambda category: []
folder_paths.get_folder_paths = lambda category: []
folder_paths.filename_list_cache = {}
folder_paths.models_dir = str(Path.cwd() / "models")
folder_paths.folder_names_and_paths = {}
sys.modules.setdefault("server", server)
sys.modules.setdefault("folder_paths", folder_paths)
sys.path.insert(0, str(Path.cwd().parent))

from ComfyUI_FindModels.find_models import (  # noqa: E402
    _enrich_workflow_packages,
    _installed_lookup,
    _installed_matches,
)


def installed_state() -> dict:
    return {
        "plugins": [
            {"name": "ComfyMath", "directory": "ComfyMath", "repo": "evanspearman/ComfyMath", "disabled": False},
            {"name": "ComfyUI-Off", "directory": "ComfyUI-Off.disabled", "repo": "", "disabled": True},
        ]
    }


class InstalledLookupTests(unittest.TestCase):
    def test_directory_name_drops_disabled_suffix(self):
        by_dir, by_repo = _installed_lookup(installed_state())
        self.assertIn("comfyui-off", by_dir)
        self.assertIn("evanspearman/comfymath", by_repo)

    def test_package_matched_by_repo_and_by_directory(self):
        by_dir, by_repo = _installed_lookup(installed_state())
        self.assertEqual(
            _installed_matches({"id": "evanspearman/ComfyMath"}, by_dir, by_repo), ["ComfyMath"]
        )
        self.assertEqual(_installed_matches({"id": "ComfyUI-Off"}, by_dir, by_repo), ["ComfyUI-Off.disabled"])
        self.assertEqual(_installed_matches({"id": "__unknown__"}, by_dir, by_repo), [])


class EnrichPackageTests(unittest.TestCase):
    def test_precise_candidate_is_selected_and_labelled_pending(self):
        packages = [{"id": "evanspearman/ComfyMath", "title": "evanspearman/ComfyMath", "node_types": ["ComfyMath_Add"]}]
        candidates = {
            "ComfyMath_Add": [
                {
                    "id": "evanspearman/ComfyMath",
                    "repo_url": "https://github.com/evanspearman/ComfyMath",
                    "reason": "comfy_manager_node_mapping",
                    "confidence": 0.99,
                }
            ]
        }
        enriched = _enrich_workflow_packages(packages, candidates, {"plugins": []})
        self.assertEqual(enriched[0]["status"], "pending")
        self.assertEqual(enriched[0]["repo"], "evanspearman/ComfyMath")
        self.assertEqual(enriched[0]["repo_url"], "https://github.com/evanspearman/ComfyMath")

    def test_search_guess_is_not_selected_automatically(self):
        packages = [{"id": "__unknown__", "title": "未知包", "known": False, "node_types": ["Foo_Bar"]}]
        candidates = {
            "Foo_Bar": [
                {"id": "someone/ComfyUI-Foo", "repo_url": "https://github.com/someone/ComfyUI-Foo", "reason": "github_search", "confidence": 0.7}
            ]
        }
        enriched = _enrich_workflow_packages(packages, candidates, {"plugins": []})
        self.assertEqual(enriched[0]["status"], "unknown")
        self.assertEqual(enriched[0]["repo"], "")
        self.assertEqual(len(enriched[0]["candidates"]), 1)
        self.assertEqual(enriched[0]["key"], "__unknown__:foo_bar")

    def test_installed_package_is_marked(self):
        packages = [{"id": "evanspearman/ComfyMath", "title": "ComfyMath", "node_types": ["ComfyMath_Add"]}]
        enriched = _enrich_workflow_packages(packages, {}, installed_state())
        self.assertEqual(enriched[0]["status"], "installed")
        self.assertEqual(enriched[0]["installed_as"], ["ComfyMath"])


if __name__ == "__main__":
    unittest.main()
