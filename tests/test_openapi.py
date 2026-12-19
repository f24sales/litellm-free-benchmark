import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main


class OpenApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def test_api_security_and_png(self):
        paths = self.client.get("/openapi.json").json()["paths"]
        self.assertNotIn("/login", paths)
        for path, methods in paths.items():
            for operation in methods.values():
                self.assertEqual(operation["security"], [{"Bearer": []}, {"Session": []}], path)
                self.assertNotIn("authorization", [
                    p["name"].lower() for p in operation.get("parameters", [])])
        png = paths["/api/renderings/{name}/{cand}/{view}"]["get"]["responses"]
        self.assertEqual(list(png["200"]["content"]), ["image/png"])
        self.assertIn("409", png)

    def test_docs_use_local_assets(self):
        docs = self.client.get("/docs")
        self.assertEqual(docs.status_code, 200)
        for filename in ("swagger-ui.css", "swagger-ui-bundle.js"):
            path = "/static-offline-docs/" + filename
            self.assertIn(path, docs.text)
            self.assertEqual(self.client.get(path).status_code, 200)

    @patch.object(main, "BEARER", "example")
    @patch.object(main, "call", return_value={"status": "ready"})
    def test_auth_alternatives(self, broker):
        self.assertEqual(self.client.get("/health").status_code, 401)
        self.assertEqual(self.client.post("/api/renderings/demo/plot").status_code, 401)
        broker.assert_not_called()
        self.assertEqual(self.client.get("/health", headers={"Authorization": "Bearer example"}).status_code, 200)
        self.client.cookies.set("orchestrator_bearer", "example")
        self.assertEqual(self.client.get("/health").status_code, 200)
