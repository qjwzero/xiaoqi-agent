"""Cover bounded image work and heading extraction without external dependencies."""

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from interview_preview.document_images import ImageDescription, ImageEvidence, ImageInputError, ImageReference, read_document_images
from interview_preview.library import parse_markdown, vectorize_images
from interview_preview.processing import ProcessingSettings


def check_headings():
    first = "https://cdn.nlark.com/first.png"
    second = "https://cdn.nlark.com/second.png"
    metrics = {"text_characters": 0, "image_references": 0}
    source = (
        f"# 文档\n## 父节\n### 已有小节\n### ![]({first})\n"
        f"## ![]({second}) 第二节\n正文片段\n\n![]({second})"
    )
    chunks, refs = parse_markdown(source, "demo.md", metrics)
    assert chunks == [("文档", "第二节", "正文片段")]
    assert [(ref.section, ref.url) for ref in refs] == [("父节", first), ("第二节", second)]
    assert metrics["image_references"] == 3


async def check_images():
    class Reader:
        active = 0
        peak = 0

        async def read(self, url):
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(.002)
                if url.endswith("/4.png"):
                    request = httpx.Request("GET", url)
                    raise httpx.HTTPStatusError("404", request=request, response=httpx.Response(404, request=request))
                if url.endswith("/6.png"):
                    raise ImageInputError("格式不支持。")
                return ImageEvidence("image/png", b"test", ImageDescription(title="图", description="说明"))
            finally:
                self.active -= 1

    refs = [ImageReference(f"https://cdn.nlark.com/{n}.png", "文档", "正文") for n in range(1, 101)]
    loop = asyncio.get_running_loop()
    reader = Reader()
    with tempfile.TemporaryDirectory() as spool:
        directory = Path(spool)
        settings = ProcessingSettings(image_concurrency=3)
        outcomes = await read_document_images(reader, refs, directory, settings, loop.time() + 5)
        assert reader.peak == 3 and reader.active == 0
        assert [item.number for item in outcomes] == list(range(1, 101))
        assert outcomes[3].status == "failed" and outcomes[5].status == "skipped"
        assert len(list(directory.iterdir())) == 98
        assert outcomes[0].image.path.read_bytes() == b"test"

        async def write(items, _lease):
            item, = items
            if item.id.endswith(":2"):
                raise httpx.ConnectError("offline")
            return [(item.id, item.id, b"vector")]

        vector = AsyncMock()
        vector.prepare_document.side_effect = write
        doc = {"id": "doc", "lease": "lease", "kind": "technical", "project_name": None}
        indexed, cache = await vectorize_images(vector, doc, outcomes[:3], 0, loop.time() + 5)
        assert [item.status for item in indexed] == ["success", "failed", "success"]
        assert [row[0] for row in cache] == ["doc:lease:1", "doc:lease:3"]

        timed_out = await read_document_images(reader, refs, directory, settings, loop.time() + .0002)
        assert all(item.status == "skipped" for item in timed_out)
        assert reader.active == 0
    assert not directory.exists()


if __name__ == "__main__":
    check_headings()
    asyncio.run(check_images())
    print("Heading images, 100-image concurrency, timeout, spooling and vector failure isolation passed.")
