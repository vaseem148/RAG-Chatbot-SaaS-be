"""Three small models that run on the processor of the server.

* The embedder (multilingual-e5-small) turns texts of 100 languages into 384 numbers: near means similar.
* The judge (multilingual-reranker-small) reads a question together with a passage and scores how well
  the passage answers it. It decides what Sanad knows and what it does not.
* The reader (tinyroberta, trained on SQuAD 2 with unanswerable questions) points to the exact words, and
  gives a second opinion for English questions.

They are downloaded once (about 520 MB), from fixed versions, and checked against their SHA-256.
"""

import asyncio
import contextlib
import hashlib
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx
import numpy as np
import structlog

log = structlog.get_logger("models")

DIMENSIONS = 384
Vector = np.ndarray[Any, np.dtype[np.float32]]


@dataclass(frozen=True)
class ModelFile:
    model: str
    name: str
    url: str
    sha256: str
    size: int


def _files(
    model: str, repo: str, revision: str, onnx: str, onnx_sha: str, onnx_size: int, tok_sha: str, tok_size: int
) -> list[ModelFile]:
    base = f"https://huggingface.co/{repo}/resolve/{revision}"
    return [
        ModelFile(model, "model.onnx", f"{base}/{onnx}", onnx_sha, onnx_size),
        ModelFile(model, "tokenizer.json", f"{base}/tokenizer.json", tok_sha, tok_size),
    ]


FILES = [
    *_files("embedder", "Xenova/multilingual-e5-small", "761b726dd34fb83930e26aab4e9ac3899aa1fa78", "onnx/model_int8.onnx",
            "4d24e2bc01a447951524466ef533e52944bf48509e6552810bcee1a2711cb02c", 118_054_593,
            "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39", 17_082_730),
    *_files("judge", "Horizon-Labs/multilingual-reranker-small", "71cee4be46041e0d204350b57189e5903fe735e1", "onnx/model_quantized.onnx",
            "f913154682468bfe92d6a7e02ed4e994e548c112fddc74452b573b17c949046e", 268_407_694,
            "7925f638b5444897efe3b4608eed56c1652f0ed39c2662c8302de1bc264c6088", 34_363_439),
    *_files("reader", "onnx-community/tinyroberta-squad2-ONNX", "7c9f69b7e6228375169a4553bcfa6639152e3a69", "onnx/model_int8.onnx",
            "4db70e7a019e32bf652fb9d30a5c24d18b6949fae2f1dd00d9fe6d43052b77cd", 82_141_214,
            "7b62d797c95d1563d3467f48daad0eca3e150f2d587e7e687b557c9ef1b25473", 3_558_647),
]  # fmt: skip


@dataclass(frozen=True)
class Span:
    """Where the reader sees the answer, and how much more likely that is than "no answer here"."""

    start: int
    end: int
    margin: float


class Models(Protocol):
    """What the engine needs. The tests use a small stand-in without the download."""

    @property
    def ready(self) -> bool: ...
    async def prepare(self) -> None: ...
    async def embed_question(self, text: str) -> Vector: ...
    async def embed_passages(self, texts: Sequence[str]) -> Vector: ...
    async def judge(self, question: str, passages: Sequence[str]) -> list[float]: ...
    async def read(self, question: str, passages: Sequence[str]) -> list[Span]: ...


State = Literal["missing", "downloading", "loading", "ready", "failed"]


class LocalModels:
    def __init__(self, folder: str | Path, threads: int = 4) -> None:
        self.folder = Path(folder)
        self.threads = threads
        self.state: State = "missing"
        self.progress = 0.0
        self.error = ""
        self._parts: dict[str, Any] = {}
        # Questions and the reading of new documents do not wait for each other. Pairs are judged one by
        # one, four at a time: that is twice as fast as a batch, where short texts pay for long ones.
        self._now = ThreadPoolExecutor(2, thread_name_prefix="models")
        self._pairs = ThreadPoolExecutor(4, thread_name_prefix="models-judge")
        self._later = ThreadPoolExecutor(1, thread_name_prefix="models-index")

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    # --- Files -----------------------------------------------------------------------------------

    def missing(self) -> list[ModelFile]:
        def there(f: ModelFile) -> bool:
            path = self.folder / f.model / f.name
            return path.exists() and path.stat().st_size == f.size

        return [f for f in FILES if not there(f)]

    async def prepare(self) -> None:
        """Download what is missing and load the models. Runs in the background after the start."""
        try:
            wanted = self.missing()
            if wanted:
                self.state = "downloading"
                log.info("models_download", files=len(wanted), mb=round(sum(f.size for f in wanted) / 1e6))
                await self._download(wanted)
            self.state = "loading"
            await asyncio.get_running_loop().run_in_executor(self._now, self._load)
            self.state, self.progress = "ready", 1.0
            log.info("models_ready")
        except (httpx.HTTPError, OSError, ValueError) as exc:
            self.state, self.error = "failed", f"{type(exc).__name__}: {exc}"[:300]
            log.error("models_failed", error=self.error)

    async def _download(self, files: list[ModelFile]) -> None:
        total, done = sum(f.size for f in files), 0
        async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30, read=60)) as client:
            for file in files:
                target = self.folder / file.model / file.name
                target.parent.mkdir(parents=True, exist_ok=True)
                part = target.with_suffix(target.suffix + ".part")
                for attempt in range(3):
                    digest, received = hashlib.sha256(), 0
                    try:
                        async with client.stream(
                            "GET", file.url, headers={"User-Agent": "sanad-model-download"}
                        ) as response:
                            response.raise_for_status()
                            with part.open("wb") as out:
                                async for chunk in response.aiter_bytes(1 << 20):
                                    out.write(chunk)
                                    digest.update(chunk)
                                    received += len(chunk)
                                    self.progress = (done + received) / total
                        if digest.hexdigest() != file.sha256:
                            raise ValueError(f"{file.model}/{file.name} does not have the expected content")
                        break
                    except (httpx.HTTPError, ValueError):
                        if attempt == 2:
                            raise
                        await asyncio.sleep(2 * (attempt + 1))
                part.replace(target)
                done += file.size

    # --- Loading and running ---------------------------------------------------------------------

    def _load(self) -> None:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        for model, length in (("embedder", 512), ("judge", 384), ("reader", 384)):
            options = ort.SessionOptions()
            options.intra_op_num_threads = self.threads
            options.inter_op_num_threads = 1
            options.enable_cpu_mem_arena = False  # keeps the memory of one long batch from staying taken
            options.log_severity_level = 3
            session = ort.InferenceSession(
                str(self.folder / model / "model.onnx"), options, providers=["CPUExecutionProvider"]
            )
            tokenizer = Tokenizer.from_file(str(self.folder / model / "tokenizer.json"))
            padding = tokenizer.padding or {}
            tokenizer.enable_truncation(length, strategy="longest_first" if model == "embedder" else "only_second")
            tokenizer.enable_padding(
                pad_id=padding.get("pad_id", 1 if model != "judge" else 0), pad_token=padding.get("pad_token", "<pad>")
            )
            self._parts[model] = (session, tokenizer, {i.name for i in session.get_inputs()})

    async def _call[T](self, pool: ThreadPoolExecutor, work: Callable[[], T]) -> T:
        if not self.ready:
            raise RuntimeError("The models are not loaded yet")
        return await asyncio.get_running_loop().run_in_executor(pool, work)

    def _run(self, model: str, texts: list[Any]) -> tuple[list[Any], dict[str, Any], Any]:
        session, tokenizer, names = self._parts[model]
        encoded = tokenizer.encode_batch(texts)
        feed = {
            "input_ids": np.array([e.ids for e in encoded], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in encoded], dtype=np.int64),
            "token_type_ids": np.array([e.type_ids for e in encoded], dtype=np.int64),
        }
        return encoded, feed, session.run(None, {k: v for k, v in feed.items() if k in names})

    def _embed(self, texts: Sequence[str], prefix: str, batch: int = 8) -> Vector:
        out = np.zeros((len(texts), DIMENSIONS), dtype=np.float32)
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))  # equal lengths need less padding
        for at in range(0, len(order), batch):
            rows = order[at : at + batch]
            _, feed, result = self._run("embedder", [prefix + texts[i] for i in rows])
            mask = feed["attention_mask"][..., None].astype(np.float32)
            mean = (result[0] * mask).sum(axis=1) / mask.sum(axis=1)
            out[rows] = mean / np.linalg.norm(mean, axis=1, keepdims=True)
        return out

    async def embed_question(self, text: str) -> Vector:
        result: Vector = await self._call(self._now, lambda: self._embed([text], "query: ")[0])
        return result

    async def embed_passages(self, texts: Sequence[str]) -> Vector:
        return await self._call(self._later, lambda: self._embed(texts, "passage: "))

    async def judge(self, question: str, passages: Sequence[str]) -> list[float]:
        def work(passage: str) -> float:
            _, _, result = self._run("judge", [(question, passage)])
            return float(np.asarray(result[0]).reshape(-1)[0])

        return list(
            await asyncio.gather(*(self._call(self._pairs, lambda p=p: work(p)) for p in passages))  # type: ignore[misc]
        )

    async def read(self, question: str, passages: Sequence[str]) -> list[Span]:
        def work() -> list[Span]:
            encoded, _, result = self._run("reader", [(question, p) for p in passages])
            starts, ends = result[0], result[1]
            return [best_span(e, starts[i], ends[i]) for i, e in enumerate(encoded)]

        return await self._call(self._now, work) if passages else []

    def close(self) -> None:
        for pool in (self._now, self._pairs, self._later):
            with contextlib.suppress(RuntimeError):
                pool.shutdown(wait=False, cancel_futures=True)


def best_span(encoding: Any, starts: Any, ends: Any, longest: int = 40) -> Span:
    """The pair of start and end with the highest sum, at most `longest` tokens apart."""
    inside = [i for i, s in enumerate(encoding.sequence_ids) if s == 1]
    if not inside:
        return Span(0, 0, -99.0)
    first, count = inside[0], len(inside)
    total = starts[first : first + count, None] + ends[None, first : first + count]
    allowed = np.triu(np.ones((count, count), dtype=bool)) & ~np.triu(np.ones((count, count), dtype=bool), longest)
    best = int(np.where(allowed, total, -1e9).argmax())
    start, end = best // count, best % count
    nothing = float(starts[0] + ends[0])
    return Span(
        encoding.offsets[first + start][0], encoding.offsets[first + end][1], float(total[start, end]) - nothing
    )
