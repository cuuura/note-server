"""민감 정보 감지와 마스킹 규칙 (입력 처리기·창구·중계기 공용)."""

from .detect import Finding, detect

__all__ = ["Finding", "detect"]
