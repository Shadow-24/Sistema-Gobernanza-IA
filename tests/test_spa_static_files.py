import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import main as api_main


class SPAStaticFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        root = Path(self.folder.name)
        (root / "index.html").write_text("<html>spa</html>", encoding="utf-8")
        (root / "assets").mkdir()
        (root / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
        app = FastAPI()

        @app.get("/api/ping")
        def ping() -> dict[str, bool]:
            return {"ok": True}

        app.mount("/", api_main.SPAStaticFiles(directory=root, html=True), name="frontend")
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.folder.cleanup()

    def test_client_routes_fall_back_to_index(self) -> None:
        for route in ("/riesgos", "/reportes", "/cumplimiento/detalle"):
            response = self.client.get(route)
            self.assertEqual(response.status_code, 200, route)
            self.assertIn("spa", response.text)

    def test_existing_assets_and_api_routes_are_unchanged(self) -> None:
        self.assertEqual(self.client.get("/assets/app.js").text, "console.log(1)")
        self.assertEqual(self.client.get("/api/ping").json(), {"ok": True})

    def test_missing_api_routes_and_assets_stay_404(self) -> None:
        for route in ("/api/no-existe", "/api", "/assets/falta.js", "/pdfjs/standard_fonts/x.pfb"):
            response = self.client.get(route)
            self.assertEqual(response.status_code, 404, route)
            self.assertNotIn("spa", response.text, route)


if __name__ == "__main__":
    unittest.main()
