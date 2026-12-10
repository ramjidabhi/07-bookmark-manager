"""Unit tests for Safe Opt-In Code Injection, Patch Generation, and Marker-Only Rollback."""

import ast
import sys
import tempfile
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TEST_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from monitoring_core.injector import (
    NODE_MARKER_START,
    PYTHON_MARKER_START,
    generate_instrumentation_patch,
    inject_code,
    revert_code,
)


class TestInjector(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_python_flask_ast_injection_and_marker_only_revert_preserves_later_edits(self):
        proj = self.base_path / "mock-py"
        proj.mkdir()
        entry_file = proj / "app.py"
        original_code = """from flask import Flask

app = Flask(__name__)

@app.route('/hello')
def hello():
    return 'world'

if __name__ == '__main__':
    app.run(port=5000)
"""
        entry_file.write_text(original_code)

        info = {
            "name": "mock-py",
            "short_name": "mock-py",
            "language": "Python",
            "framework": "Flask",
            "entry_file": entry_file,
            "backend_dir": proj,
        }

        self.assertTrue(inject_code(info))
        injected_code = entry_file.read_text()
        self.assertIn(PYTHON_MARKER_START, injected_code)
        self.assertIn("if not monitoring.init_monitoring(app):", injected_code)
        self.assertTrue((proj / "monitoring.py").is_file())
        ast.parse(injected_code)

        # Simulate developer adding a new route AFTER monitoring injection
        edited_code = injected_code.replace(
            "if __name__ == '__main__':",
            "@app.route('/added-later')\ndef added_later():\n    return 'keep-me'\n\nif __name__ == '__main__':",
        )
        entry_file.write_text(edited_code)

        # Idempotency check
        self.assertTrue(inject_code(info))
        self.assertEqual(entry_file.read_text().count(PYTHON_MARKER_START), 1)

        # Marker-only revert must remove auto-monitoring WITHOUT deleting '/added-later'
        self.assertTrue(revert_code(info))
        reverted_code = entry_file.read_text()
        self.assertNotIn(PYTHON_MARKER_START, reverted_code)
        self.assertFalse((proj / "monitoring.py").exists())
        self.assertIn("def hello():", reverted_code)
        self.assertIn("def added_later():", reverted_code)

    def test_fastapi_supported_and_unsupported_python_fails_loudly(self):
        # 1. Valid FastAPI app succeeds and generates ASGI mount helper
        proj_ok = self.base_path / "fastapi-ok"
        proj_ok.mkdir()
        main_ok = proj_ok / "main.py"
        main_ok.write_text("from fastapi import FastAPI\n\napp = FastAPI()\n")
        res_ok = inject_code({
            "name": "fastapi-ok",
            "short_name": "fastapi-ok",
            "language": "Python",
            "framework": "FastAPI",
            "entry_file": main_ok,
            "backend_dir": proj_ok,
        })
        self.assertTrue(res_ok)
        mon_py = (proj_ok / "monitoring.py").read_text()
        self.assertIn("make_asgi_app", mon_py)
        self.assertIn("app_http_requests_total", mon_py)

        # 2. Unsupported Python framework (Django) or missing app= must fail loudly without modifying files
        proj_bad = self.base_path / "django-bad"
        proj_bad.mkdir()
        manage_py = proj_bad / "manage.py"
        original = "import sys\nprint('django')\n"
        manage_py.write_text(original)
        res_bad = inject_code({
            "name": "django-bad",
            "short_name": "django-bad",
            "language": "Python",
            "framework": "Django",
            "entry_file": manage_py,
            "backend_dir": proj_bad,
        })
        self.assertFalse(res_bad)
        self.assertEqual(manage_py.read_text(), original)
        self.assertFalse((proj_bad / "monitoring.py").exists())

        # 3. FastAPI file lacking recognizable `app = FastAPI()` fails loudly
        proj_noapp = self.base_path / "fastapi-noapp"
        proj_noapp.mkdir()
        noapp_py = proj_noapp / "main.py"
        noapp_py.write_text("def create_app():\n    return object()\n")
        res_noapp = inject_code({
            "name": "fastapi-noapp",
            "short_name": "fastapi-noapp",
            "language": "Python",
            "framework": "FastAPI",
            "entry_file": noapp_py,
            "backend_dir": proj_noapp,
        })
        self.assertFalse(res_noapp)
        self.assertFalse((proj_noapp / "monitoring.py").exists())

    def test_node_injection_and_marker_only_revert(self):
        proj = self.base_path / "mock-node"
        proj.mkdir()
        entry_file = proj / "server.js"
        original_code = """const express = require('express');
const app = express();

app.get('/api/users', (req, res) => res.json([]));

app.listen(3000, () => console.log('Ready'));
"""
        entry_file.write_text(original_code)

        info = {
            "name": "mock-node",
            "short_name": "mock-node",
            "language": "Node.js",
            "framework": "Express.js",
            "entry_file": entry_file,
            "backend_dir": proj,
        }

        self.assertTrue(inject_code(info))
        injected_code = entry_file.read_text()
        self.assertIn(NODE_MARKER_START, injected_code)
        self.assertIn("monitoring.telemetryMiddleware", injected_code)
        self.assertTrue((proj / "monitoring.js").is_file())

        # Add route after injection
        entry_file.write_text(injected_code + "\napp.get('/later', (req, res) => res.send('ok'));\n")

        self.assertTrue(revert_code(info))
        reverted = entry_file.read_text()
        self.assertNotIn(NODE_MARKER_START, reverted)
        self.assertFalse((proj / "monitoring.js").exists())
        self.assertIn("/later", reverted)

    def _go_info(self, proj, entry_file, framework="net/http"):
        return {"name": proj.name, "short_name": proj.name, "language": "Go", "framework": framework,
                "entry_file": entry_file, "backend_dir": proj}

    def test_go_net_http_injection_wraps_handler_and_reverts_exactly(self):
        proj = self.base_path / "mock-go"
        proj.mkdir()
        entry_file = proj / "main.go"
        original_code = """package main

import (
    "log"
    "net/http"
)

func main() {
    http.HandleFunc("/ping", func(w http.ResponseWriter, r *http.Request) {
        w.Write([]byte("pong"))
    })
    log.Fatal(http.ListenAndServe(":8080", nil))
}
"""
        entry_file.write_text(original_code)
        info = self._go_info(proj, entry_file)

        self.assertTrue(inject_code(info))
        injected = entry_file.read_text()
        self.assertIn("umbWrap(nil)", injected)
        helper_files = sorted(p.name for p in proj.glob("umb_monitoring*.go"))
        self.assertGreaterEqual(len(helper_files), 1)

        revert_code(info)
        self.assertEqual(entry_file.read_text(), original_code)
        self.assertEqual(sorted(p.name for p in proj.glob("umb_monitoring*.go")), [])

    def test_go_unsupported_router_changes_nothing(self):
        proj = self.base_path / "fiber-go"
        proj.mkdir()
        entry_file = proj / "main.go"
        original_code = """package main

import "github.com/gofiber/fiber/v2"

func main() {
    app := fiber.New()
    app.Get("/", func(c *fiber.Ctx) error { return c.SendString("hi") })
    app.Listen(":8080")
}
"""
        entry_file.write_text(original_code)
        self.assertFalse(inject_code(self._go_info(proj, entry_file, "Fiber")))
        self.assertEqual(entry_file.read_text(), original_code)
        self.assertEqual(list(proj.glob("umb_monitoring*.go")), [])

    def test_non_destructive_patch_generation(self):
        proj = self.base_path / "patch-py"
        proj.mkdir()
        entry = proj / "app.py"
        original = "from flask import Flask\napp = Flask(__name__)\n"
        entry.write_text(original)
        patch_res = generate_instrumentation_patch(
            {
                "name": "patch-py",
                "short_name": "patch-py",
                "language": "Python",
                "framework": "Flask",
                "entry_file": entry,
            },
            proj / ".monitoring" / "instrumentation" / "patches",
        )
        self.assertTrue(patch_res["supported"])
        self.assertIsNotNone(patch_res["patch_file"])
        self.assertEqual(entry.read_text(), original)


if __name__ == "__main__":
    unittest.main()
