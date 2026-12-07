# v0.1.0
# {
#   "Seq": [
#     { "Depends": "py-lib-genlayer-embeddings:latest" },
#     { "Depends": "py-genlayer:latest" }
#   ]
# }

import typing

import genlayer as gl
import genlayer_embeddings as gle
import numpy as np


@gl.storage.allow
class DoubledEuclidean:
    def __call__(self, a, b):
        return 2 * np.sqrt(np.sum((a - b) ** 2))


Vec2 = gle.VecDB[np.float32, typing.Literal[2], str, gle.EuclideanDistance]


class VecDBContract(gl.contract.Contract):
    euclid: gle.VecDB[np.float32, typing.Literal[2], str, gle.EuclideanDistance]
    manhattan: gle.VecDB[np.float32, typing.Literal[2], str, gle.ManhattanDistance]
    doubled: gle.VecDB[np.float32, typing.Literal[2], str, DoubledEuclidean]
    texts: gle.VecDB[np.float32, typing.Literal[384], str, gle.EuclideanDistance]

    def __init__(self):
        pass

    @gl.public.write
    def insert(self, x: int, y: int, value: str) -> None:
        key = np.array([x, y], dtype=np.float32)
        self.euclid.insert(key, value)
        self.manhattan.insert(key, value)
        self.doubled.insert(key, value)

    @gl.public.view
    def nearest(self, x: int, y: int) -> list[str]:
        query = np.array([x, y], dtype=np.float32)
        return [
            f"{el.value}:{float(el.distance):g}"
            for db in (
                gl.storage.copy_to_memory(self.euclid),
                self.manhattan,
                self.doubled,
            )
            for el in db.knn(query, 1)
        ]

    @gl.public.write
    def remove(self, value: str) -> None:
        for db in (self.euclid, self.manhattan, self.doubled):
            for el in db:
                if el.value == value:
                    el.remove()

    @gl.public.view
    def ids(self) -> list[str]:
        return [f"{el.id}:{el.value}" for el in self.euclid]

    @gl.public.write
    def insert_raw(self, key: list[int], float64: bool) -> None:
        dtype = np.float64 if float64 else np.float32
        self.euclid.insert(np.array(key, dtype=dtype), "raw")

    @gl.public.view
    def construct_in_memory(self) -> str:
        Vec2()
        return "constructed"

    @gl.public.view
    def allocate_in_memory(self) -> list[str]:
        db = gl.storage.inmem_allocate(Vec2)
        db.insert(np.array([1, 0], dtype=np.float32), "a")
        db.insert(np.array([0, 3], dtype=np.float32), "b")
        return [
            f"{el.value}:{el.distance:g}" for el in db.knn(np.zeros(2, np.float32), 5)
        ]

    @gl.public.write
    def add_text(self, text: str) -> None:
        self.texts.insert(gle.SentenceTransformer("all-MiniLM-L6-v2")(text), text)

    @gl.public.view
    def closest_text(self, text: str) -> list[str]:
        for embed in (
            gle.SentenceTransformer("all-MiniLM-L6-v2"),
            gle.SentenceTransformerFromPath("/models/all-MiniLM-L6-v2"),
        ):
            assert embed(text).shape == (384,)
        query = gle.SentenceTransformer("all-MiniLM-L6-v2")(text)
        return [f"{el.value}:{float(el.distance):g}" for el in self.texts.knn(query, 1)]
