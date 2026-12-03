"""The embedding worker's batched CLIP API (``prepare_image`` /
``prepare_video`` / ``encode_prepared``) on top of a test fake's per-file
``compute_image_embedding`` / ``compute_video_embedding``: a fake keeps
choosing each file's vector from its path."""

from typing import Any, List, Optional, Sequence

from metascan.core.embedding_manager import PreparedMedia

_VIDEO = (".mp4", ".webm", ".mov")


class PerFileBatching:
    def media_preparer(self) -> None:
        return None  # no picklable preparer: the worker decodes on threads

    def pin_cpu_threads_for_gpu(self) -> bool:
        return False

    def prepare_image(self, path: str, want_phash: bool = False) -> PreparedMedia:
        return PreparedMedia(path=path, frames=[path])

    def prepare_video(
        self, path: str, num_keyframes: int = 4, want_phash: bool = False
    ) -> PreparedMedia:
        return PreparedMedia(path=path, frames=[path])

    def encode_prepared(self, items: Sequence[PreparedMedia]) -> List[Optional[Any]]:
        out: List[Optional[Any]] = []
        for item in items:
            if not item.frames:
                out.append(None)
            elif item.path.lower().endswith(_VIDEO):
                out.append(self.compute_video_embedding(item.path))  # type: ignore[attr-defined]
            else:
                out.append(self.compute_image_embedding(item.path))  # type: ignore[attr-defined]
        return out
