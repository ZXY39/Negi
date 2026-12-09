import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import HTTPException

from g3ku.runtime.api.websocket_ceo import get_ceo_local_file


class CeoLocalFileApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_file_is_served_inline(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "note.txt"
            path.write_text("hello", encoding="utf-8")

            response = await get_ceo_local_file(path=str(path))

            self.assertEqual(str(response.path), str(path))
            self.assertTrue(response.headers.get("content-disposition", "").startswith("inline"))

    async def test_directory_is_rejected(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaises(HTTPException) as ctx:
                await get_ceo_local_file(path=tmp)
            self.assertEqual(ctx.exception.status_code, 404)

    async def test_missing_file_is_rejected(self):
        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.txt"
            with self.assertRaises(HTTPException) as ctx:
                await get_ceo_local_file(path=str(missing))
            self.assertEqual(ctx.exception.status_code, 404)

    async def test_empty_path_is_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            await get_ceo_local_file(path="   ")
        self.assertEqual(ctx.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
