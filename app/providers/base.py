from __future__ import annotations

from abc import ABC, abstractmethod

from app.diff_parser import FileDiff
from app.models import Finding


class ReviewProvider(ABC):
    @abstractmethod
    async def review_chunk(self, files: list[FileDiff]) -> list[Finding]:
        raise NotImplementedError
