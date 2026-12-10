import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.api import run_routes
from app.services import store as store_module
from app.services.store import RowResult, RunStore


class RunExportTests(unittest.TestCase):
    def test_error_export_streams_rows_from_run_store(self):
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(store_module, "BASE_RUNS_DIR", temp_dir):
            store = RunStore.create("user-1", {}, [{}])
            store.save_extracted(0, [{"Name": "=SUM(A1:A2)"}])
            store.ensure_pass(0, 1, "Standard Sync", "insert")
            store.seed(0, 1, [(0, "source-1", "pending", None)])
            store.save_results(0, 1, [RowResult(0, "error", error="Invalid value")])

            with patch.object(run_routes, "_open_run", return_value=store):
                response = run_routes.export_run_results(
                    store.run_id,
                    "error",
                    SimpleNamespace(id="user-1"),
                )

                async def collect():
                    chunks = [chunk async for chunk in response.body_iterator]
                    return "".join(chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk for chunk in chunks)

                body = asyncio.run(collect())

            self.assertIn("Name,Error", body)
            self.assertIn("'=SUM(A1:A2),Invalid value", body)
            self.assertIn("attachment;", response.headers["content-disposition"])


if __name__ == "__main__":
    unittest.main()
